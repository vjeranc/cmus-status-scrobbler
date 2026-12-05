#!/usr/bin/env python3
"""
cmus_status_scrobbler entry point and core logic.

Design: a ReaderT-like pattern where effectful operations are captured in
explicit env objects (HTTP/DB) built from fully-resolved config. Pure
functions (parsing, scrobble decision logic) sit at the top level, while
effectful programs (auth, update scrobble state) take envs first to keep
dependencies explicit and tests configurable.
"""
from __future__ import annotations

import argparse
import dataclasses
import configparser
import datetime
import hashlib
import itertools as it
import json
import logging
import os
import pickle
import sqlite3
import time
import urllib.error
import urllib.parse as up
import urllib.request as ur
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from operator import attrgetter
from typing import (
    Annotated,
    Dict,
    List,
    NamedTuple,
    Optional,
    TYPE_CHECKING,
    TypeVar,
    Union,
    get_args,
    get_origin,
    get_type_hints,
)
if TYPE_CHECKING:
	from typing_extensions import TypeAlias
STATUS_STOPPED = 'stopped'
STATUS_PLAYING = 'playing'
STATUS_PAUSED = 'paused'

SCROBBLER_GET_TOKEN = 'auth.gettoken'
SCROBBLER_GET_SESSION = 'auth.getsession'
SCROBBLER_NOW_PLAYING = 'track.updateNowPlaying'
SCROBBLER_SCROBBLE = 'track.scrobble'

JSONValue: 'TypeAlias' = Union[str, int, float, bool, None, List['JSONValue'],
                               Dict[str, 'JSONValue']]


@dataclass(frozen=True)
class ArgDef:
	flags: tuple[str, ...]
	help: str
	action: Optional[str] = None
	required: bool = False


@dataclass(frozen=True)
class Args:
	auth: Annotated[
	    bool,
	    ArgDef(
	        flags=('--auth', ),
	        help="Add if you're missing session_key in .ini file.",
	        action='store_true',
	    ),
	]
	ini: Annotated[
	    str,
	    ArgDef(
	        flags=('--ini', ),
	        help='Path to .ini configuration file.',
	    ),
	]
	db_path: Annotated[
	    str,
	    ArgDef(
	        flags=('--db-path', ),
	        help='Path to sqlite3 database',
	    ),
	]
	log_path: Annotated[
	    Optional[str],
	    ArgDef(
	        flags=('--log-path', ),
	        help=
	        'If given logging will be saved to desired path (default: no logging)',
	    ),
	]
	log_db: Annotated[
	    bool,
	    ArgDef(
	        flags=('--log-db', ),
	        help='If given, SQL queries are logged',
	        action='store_true',
	    ),
	]
	cur_time: Annotated[
	    Optional[float],
	    ArgDef(
	        flags=('--cur-time', ),
	        help='Override current time for status update (unix timestamp).',
	    ),
	]


@dataclass(frozen=True)
class AppDefaults:
	config_path: str
	db_path: str
	db_connect_timeout: int
	db_connect_retry_attempts: int
	db_connect_retry_sleep_secs: int
	scrobble_batch_size: int
	http_user_agent: str
	http_default_timeout_secs: float
	http_scrobble_timeout_secs: float


class Secret:
	"""Explicitly reveal credentials only where their plaintext is required."""
	__slots__ = ('__value', )

	def __init__(self, value: str) -> None:
		self.__value = value

	def __repr__(self) -> str:
		return '<REDACTED>'

	def reveal(self) -> str:
		return self.__value


@dataclass(frozen=True)
class GlobalConfig:
	api_key: Secret
	shared_secret: Secret
	db_path: str
	log_db: bool
	now_playing: bool
	format_xml: bool
	log_path: Optional[str]


@dataclass(frozen=True)
class ServiceConfig:
	name: str
	api_url: str
	auth_url: str
	api_key: Secret
	shared_secret: Secret
	session_key: Optional[Secret]
	now_playing: bool
	format_xml: bool


@dataclass(frozen=True)
class AppConfig:
	global_config: GlobalConfig
	services: list[ServiceConfig]


class Status(NamedTuple):
	status: str
	file: str
	artist: Optional[str]
	albumartist: Optional[str]
	album: Optional[str]
	discnumber: Optional[Union[str, int]]
	tracknumber: Optional[str]
	title: Optional[str]
	date: Optional[str]
	duration: Optional[Union[str, int]]
	musicbrainz_trackid: Optional[str]
	cur_time: float


def build_parser(args_type: type[Args],
                 defaults: AppDefaults) -> argparse.ArgumentParser:
	arg_defaults = args_type(
	    auth=False,
	    ini=os.path.expanduser(defaults.config_path),
	    db_path=os.path.expanduser(defaults.db_path),
	    log_path=None,
	    log_db=False,
	    cur_time=None,
	)
	parser = argparse.ArgumentParser(description='Scrobbling.')
	type_hints = get_type_hints(args_type, include_extras=True)
	for field in dataclasses.fields(args_type):
		hint = type_hints[field.name]
		arg_def: Optional[ArgDef] = None
		base_type = hint
		if get_origin(hint) is Annotated:
			args = get_args(hint)
			base_type = args[0]
			for meta in args[1:]:
				if isinstance(meta, ArgDef):
					arg_def = meta
		if arg_def is None:
			raise ValueError(f'Missing ArgDef for {field.name}')
		arg_type = base_type
		origin = get_origin(base_type)
		if origin is Union:
			args = get_args(base_type)
			if len(args)!=2 or type(None) not in args:
				raise ValueError(
				    f'Unsupported union type for {field.name}: {base_type}')
			arg_type = args[0] if args[1] is type(None) else args[1]
		if arg_def.action in {'store_true', 'store_false'}:
			if arg_type is not bool:
				raise ValueError(
				    f'Action {arg_def.action} requires bool for {field.name}')
		elif arg_type not in {str, int, float}:
			raise ValueError(f'Unsupported type for {field.name}: {arg_type}')
		default_value = getattr(arg_defaults, field.name)
		if arg_def.action is not None:
			parser.add_argument(
			    *arg_def.flags,
			    action=arg_def.action,
			    default=default_value,
			    required=arg_def.required,
			    help=arg_def.help,
			)
		else:
			parser.add_argument(
			    *arg_def.flags,
			    type=arg_type,
			    default=default_value,
			    required=arg_def.required,
			    help=arg_def.help,
			)
	return parser


@dataclass(frozen=True)
class DBEnv:
	create: Callable[[], None]
	get_status_updates: Callable[[], list[Status]]
	clear: Callable[[], None]
	save_status_updates: Callable[[list[Status]], None]


def make_db_env(
    *,
    con: sqlite3.Connection,
    table_name: str,
) -> DBEnv:

	def status_db_table() -> str:
		return f'status_updates_{table_name}'

	def create() -> None:
		con.execute(
		    f'CREATE TABLE IF NOT EXISTS {status_db_table()} (pickle BLOB)')

	def get_status_updates() -> list[Status]:
		cur = con.cursor()
		cur.execute(f'SELECT * FROM {status_db_table()}')
		status_updates: list[Status] = []
		for row in cur:
			loaded = pickle.loads(row[0])
			if not isinstance(loaded, Status):
				raise TypeError('Unexpected status update payload.')
			status_update = loaded
			if isinstance(status_update.cur_time, datetime.datetime):
				# FIXME remove in 3 years, assuming everyone is on latest
				status_update = status_update._replace(
				    cur_time=status_update.cur_time.timestamp())
			status_updates.append(status_update)
		return status_updates

	def clear() -> None:
		con.execute(f'DELETE FROM {status_db_table()}')

	def save_status_updates(status_updates: list[Status]) -> None:
		if not status_updates:
			return
		con.executemany(
		    f'INSERT INTO {status_db_table()}(pickle) values (?)',
		    [(pickle.dumps(su), ) for su in status_updates],
		)

	return DBEnv(
	    create=create,
	    get_status_updates=get_status_updates,
	    clear=clear,
	    save_status_updates=save_status_updates,
	)


@dataclass(frozen=True)
class AuthSession:
	session_key: Secret
	username: str


def json_field(value: JSONValue, name: str) -> JSONValue:
	if not isinstance(value, dict):
		raise ValueError(f'Missing {name} in response.')
	return value.get(name)


def response_text(value: JSONValue, name: str) -> str:
	if not isinstance(value, str):
		raise ValueError(f'Missing {name} in response.')
	return value


def xml_field(root: ET.Element, name: str) -> Optional[str]:
	element = next(root.iter(name), None)
	return element.text if element is not None else None


def parse_auth_token(payload: str, format_xml: bool) -> Secret:
	token = (xml_field(ET.fromstring(payload), 'token')
	         if format_xml else json_field(json.loads(payload), 'token'))
	return Secret(response_text(token, 'token'))


def parse_auth_session(payload: str, format_xml: bool) -> AuthSession:
	if format_xml:
		root = ET.fromstring(payload)
		key: JSONValue = xml_field(root, 'key')
		name: JSONValue = xml_field(root, 'name')
	else:
		session = json_field(json.loads(payload), 'session')
		key = json_field(session, 'key')
		name = json_field(session, 'name')
	return AuthSession(session_key=Secret(response_text(key, 'session key')),
	                   username=response_text(name, 'username'))


def parse_track_response(payload: str, format_xml: bool) -> None:
	if payload and not format_xml:
		json.loads(payload)


Response = TypeVar('Response')
RequestValue: 'TypeAlias' = Union[str, Secret]


@dataclass(frozen=True)
class HttpEnv:
	auth: Callable[[], AuthSession]
	scrobble: Callable[[list[Status]], None]
	send_now_playing: Callable[[Status], None]


def make_http_env(
    *,
    service_config: ServiceConfig,
    defaults: AppDefaults,
    logger: logging.LoggerAdapter[logging.Logger],
) -> HttpEnv:

	def to_positive_duration_text(
	        duration_value: Optional[Union[str, int]]) -> Optional[str]:
		if duration_value is None:
			return None
		try:
			duration = int(duration_value)
		except (TypeError, ValueError):
			return None
		if duration<=0:
			return None
		return str(duration)

	def send_req(
	    *,
	    method: str,
	    timeout_secs: Optional[float],
	    params: Mapping[str, Optional[RequestValue]],
	    parse_response: Callable[[str, bool], Response],
	) -> Response:

		def encode_for_request(value: RequestValue) -> bytes:
			text = value.reveal() if isinstance(value, Secret) else value
			return text.encode('utf-8', errors='ignore')

		def get_api_sig(values: dict[str, RequestValue]) -> Secret:
			sig = hashlib.md5()
			for key in sorted(values):
				sig.update(key.encode('utf-8'))
				sig.update(encode_for_request(values[key]))
			sig.update(service_config.shared_secret.reveal().encode('utf-8'))
			return Secret(sig.hexdigest())

		merged: dict[str, RequestValue] = {
		    'api_key': service_config.api_key,
		    'method': method,
		}
		merged.update(
		    (key, value) for key, value in params.items() if value is not None)
		if method!=SCROBBLER_GET_TOKEN:
			merged['api_sig'] = get_api_sig(merged)
		if not service_config.format_xml:
			merged['format'] = 'json'
		logger.info(merged)
		encoded_params = {
		    key: encode_for_request(value)
		    for key, value in merged.items()
		}
		timeout = (defaults.http_default_timeout_secs
		           if timeout_secs is None else timeout_secs)
		try:
			with ur.urlopen(
			    ur.Request(service_config.api_url,
			               headers={'User-Agent': defaults.http_user_agent}),
			    up.urlencode(encoded_params).encode(),
			    timeout=timeout,
			) as response:
				parsed = parse_response(response.read().decode('utf-8'),
				                        service_config.format_xml)
				logger.info('%s returned HTTP %s', method, response.status)
				if parsed is not None:
					logger.info(parsed)
				return parsed
		except Exception as error:
			# HTTP reason phrases and parser errors can quote the response.
			detail = (f'HTTP {error.code}' if isinstance(
			    error, urllib.error.HTTPError) else type(error).__name__)
			raise RuntimeError(f'{method} failed ({detail})') from None

	def auth() -> AuthSession:
		token = send_req(
		    method=SCROBBLER_GET_TOKEN,
		    timeout_secs=None,
		    params={},
		    parse_response=parse_auth_token,
		)
		print(f'{service_config.auth_url}?'+up.urlencode(
		    dict(token=token.reveal(),
		         api_key=service_config.api_key.reveal())))
		input('Press <Enter> after visiting the link and allowing access...')
		return send_req(
		    method=SCROBBLER_GET_SESSION,
		    timeout_secs=None,
		    params={'token': token},
		    parse_response=parse_auth_session,
		)

	def scrobble(status_updates: list[Status]) -> None:

		def make_scrobble(i: int,
		                  status_update: Status) -> dict[str, Optional[str]]:
			return {
			    f'artist[{i}]':
			    status_update.artist,
			    f'track[{i}]':
			    status_update.title,
			    f'timestamp[{i}]':
			    str(int(status_update.cur_time)),
			    f'album[{i}]':
			    status_update.album,
			    f'trackNumber[{i}]':
			    status_update.tracknumber,
			    f'mbid[{i}]':
			    status_update.musicbrainz_trackid,
			    f'albumArtist[{i}]':
			    status_update.albumartist
			    if status_update.artist!=status_update.albumartist else None,
			    f'duration[{i}]':
			    to_positive_duration_text(status_update.duration),
			}

		if not status_updates:
			return
		logger.info('Scrobbling previous tracks')
		playing_updates = [
		    update for update in status_updates
		    if update.status==STATUS_PLAYING
		]
		if not playing_updates:
			return
		batch_scrobble_request: dict[str, Optional[RequestValue]] = {
		    'sk': service_config.session_key
		}
		for i, status_update in enumerate(playing_updates):
			batch_scrobble_request.update(make_scrobble(i, status_update))
		send_req(
		    method=SCROBBLER_SCROBBLE,
		    timeout_secs=defaults.http_scrobble_timeout_secs,
		    params=batch_scrobble_request,
		    parse_response=parse_track_response,
		)

	def send_now_playing(cur: Status) -> None:
		if not service_config.now_playing or cur.status!=STATUS_PLAYING:
			return
		logger.info('Sending now playing')
		params: dict[str, Optional[RequestValue]] = dict(
		    artist=cur.artist,
		    track=cur.title,
		    album=cur.album,
		    trackNumber=cur.tracknumber,
		    duration=to_positive_duration_text(cur.duration),
		    albumArtist=cur.albumartist
		    if cur.artist!=cur.albumartist else None,
		    mbid=cur.musicbrainz_trackid,
		    sk=service_config.session_key,
		)
		try:
			send_req(
			    method=SCROBBLER_NOW_PLAYING,
			    timeout_secs=None,
			    params=params,
			    parse_response=parse_track_response,
			)
		except RuntimeError as error:
			logger.error('%s', error)

	return HttpEnv(
	    auth=auth,
	    scrobble=scrobble,
	    send_now_playing=send_now_playing,
	)


@dataclass(frozen=True)
class ScrobblingEnv:
	http: HttpEnv
	db: DBEnv
	logger: logging.LoggerAdapter[logging.Logger]


def make_scrobbling_env(
    *,
    con: sqlite3.Connection,
    http_env: HttpEnv,
    table_name: str,
    logger: logging.LoggerAdapter[logging.Logger],
) -> ScrobblingEnv:
	return ScrobblingEnv(
	    http=http_env,
	    db=make_db_env(con=con, table_name=table_name),
	    logger=logger,
	)


def parse_cmus_status_line(
    parts: Sequence[str],
    logger: logging.LoggerAdapter[logging.Logger],
) -> Status:
	logger.info(parts)
	cur_time = datetime.datetime.now(datetime.timezone.utc).timestamp()
	musicbrainz_trackid = None
	discnumber: Optional[Union[str, int]] = 1
	tracknumber = None
	date = None
	album = None
	albumartist = None
	artist = None
	status = ''
	file = ''
	title = None
	duration: Optional[Union[str, int]] = None
	for key, value in zip(parts[::2], parts[1::2]):
		if key=='cur_time':
			try:
				cur_time = float(value)
			except ValueError:
				cur_time = datetime.datetime.now(
				    datetime.timezone.utc).timestamp()
		elif key=='musicbrainz_trackid':
			musicbrainz_trackid = value
		elif key=='discnumber':
			discnumber = value
		elif key=='tracknumber':
			tracknumber = value
		elif key=='date':
			date = value
		elif key=='album':
			album = value
		elif key=='albumartist':
			albumartist = value
		elif key=='artist':
			artist = value
		elif key=='status':
			status = value
		elif key=='file':
			file = value
		elif key=='title':
			title = value
		elif key=='duration':
			try:
				duration = int(float(value))
			except ValueError:
				logger.exception(f'given duration is not a number {value}')
				duration = None
	return Status(
	    status=status,
	    file=file,
	    artist=artist,
	    albumartist=albumartist,
	    album=album,
	    discnumber=discnumber,
	    tracknumber=tracknumber,
	    title=title,
	    date=date,
	    duration=duration,
	    musicbrainz_trackid=musicbrainz_trackid,
	    cur_time=cur_time,
	)


def calculate_scrobbles(
    status_updates: Sequence[Status],
    perc_thresh: float = 0.5,
    secs_thresh: int = 4*60,
) -> tuple[list[Status], list[Status]]:

	@dataclass
	class OpenPlay:
		first: Status
		start_idx: int
		played: float = 0.0
		playing_since: float|None = None

	def played_enough(play: OpenPlay) -> bool:
		if play.first.duration is None:
			return False

		try:
			duration = float(play.first.duration)
		except (TypeError, ValueError):
			return False

		if duration<=0:
			return False

		required = min(duration*perc_thresh, secs_thresh)
		return play.played>=required

	events = sorted(status_updates, key=attrgetter("cur_time"))

	scrobbles: list[Status] = []
	current: OpenPlay|None = None

	def start(event: Status, i: int) -> OpenPlay:
		return OpenPlay(
		    first=event,
		    start_idx=i,
		    playing_since=event.cur_time,
		)

	def finish() -> None:
		nonlocal current

		if current is not None and played_enough(current):
			scrobbles.append(current.first)

		current = None

	for i, event in enumerate(events):
		if current is None:
			if event.status==STATUS_PLAYING:
				current = start(event, i)
			continue

		same_track = event.file==current.first.file

		# Close the interval since the last PLAYING transition.
		if current.playing_since is not None:
			current.played += event.cur_time-current.playing_since

			if same_track and event.status==STATUS_PAUSED:
				# Same logical play, now paused.
				current.playing_since = None
				continue

			# Anything else ended this playing segment/session.
			finish()

			if event.status==STATUS_PLAYING:
				current = start(event, i)

			continue

		# We're currently paused.
		if same_track and event.status==STATUS_PLAYING:
			# Resume the same logical play.
			current.playing_since = event.cur_time

		elif same_track and event.status==STATUS_PAUSED:
			# Duplicate pause: naturally idempotent.
			pass

		else:
			# Stop, track change, etc.
			finish()

			if event.status==STATUS_PLAYING:
				current = start(event, i)

	leftovers = (events[current.start_idx:] if current is not None else [])

	return scrobbles, leftovers


def run_update_scrobble_state(
    env: ScrobblingEnv,
    new_status_update: Status,
    scrobble_batch_size: int,
) -> None:
	env.db.create()
	status_updates = env.db.get_status_updates()
	status_updates.append(new_status_update)
	env.db.save_status_updates([new_status_update])
	scrobbles, leftovers = calculate_scrobbles(status_updates)
	failed_scrobbles: list[Status] = []
	for i in range(0, len(scrobbles), scrobble_batch_size):
		try:
			env.http.scrobble(scrobbles[i:i+scrobble_batch_size], )
		except Exception:
			env.logger.exception('Scrobbling failed')
			# tracks need to be scrobbled in correct order. If the first
			# batch fails then other batches need to be left for later too.
			failed_scrobbles.extend(scrobbles[i:])
			break
	env.db.clear()
	env.db.save_status_updates(failed_scrobbles+leftovers)


def setup_logging(log_path: Optional[str]) -> None:
	tmp_dir = '/tmp'
	for name in ['TMPDIR', 'TEMP', 'TEMPDIR', 'TMP']:
		value = os.environ.get(name)
		if value is not None:
			tmp_dir = value
			break
	logging.basicConfig(
	    filename=log_path or os.path.join(tmp_dir, 'cmus_scrobbler.log'),
	    datefmt='%Y-%m-%d %H:%M:%S',
	    format=
	    '%(process)d %(asctime)s %(levelname)s %(name)s %(service)s %(message)s',
	    level=logging.DEBUG,
	)


def get_conf(conf_path: str) -> configparser.ConfigParser:
	if not os.path.exists(conf_path):
		raise FileNotFoundError(f'{conf_path} does not exist.')
	conf = configparser.ConfigParser()
	with open(conf_path, 'r') as handle:
		conf.read_file(handle)
	return conf


def read_secret(section: configparser.SectionProxy,
                name: str) -> Optional[Secret]:
	value = section.get(name)
	return None if value is None else Secret(value)


def read_global_config(
    conf: configparser.ConfigParser,
    *,
    default_db_path: str,
    default_log_db: bool,
) -> GlobalConfig:
	api_key = read_secret(conf['global'], 'api_key')
	shared_secret = read_secret(conf['global'], 'shared_secret')
	if api_key is None or shared_secret is None:
		raise KeyError('Missing api_key/shared_secret in global config.')
	return GlobalConfig(
	    api_key=api_key,
	    shared_secret=shared_secret,
	    db_path=conf['global'].get('db_path', default_db_path),
	    log_db=conf['global'].getboolean('log_db', fallback=default_log_db),
	    now_playing=conf['global'].getboolean('now_playing', fallback=False),
	    format_xml=conf['global'].getboolean('format_xml', fallback=False),
	    log_path=conf['global'].get('log_path'),
	)


def read_service_config(
    conf: configparser.ConfigParser,
    global_config: GlobalConfig,
    section: str,
) -> ServiceConfig:
	api_url = conf[section].get('api_url')
	auth_url = conf[section].get('auth_url')
	if api_url is None or auth_url is None:
		raise KeyError(f'Missing api_url/auth_url for {section}.')
	return ServiceConfig(
	    name=section,
	    api_url=api_url,
	    auth_url=auth_url,
	    api_key=read_secret(conf[section], 'api_key') or global_config.api_key,
	    shared_secret=read_secret(conf[section], 'shared_secret')
	    or global_config.shared_secret,
	    session_key=read_secret(conf[section], 'session_key'),
	    now_playing=conf[section].getboolean(
	        'now_playing',
	        global_config.now_playing,
	    ),
	    format_xml=conf[section].getboolean(
	        'format_xml',
	        global_config.format_xml,
	    ),
	)


def build_app_config(
    conf: configparser.ConfigParser,
    *,
    default_db_path: str,
    default_log_db: bool,
) -> AppConfig:
	global_config = read_global_config(
	    conf,
	    default_db_path=default_db_path,
	    default_log_db=default_log_db,
	)
	services: list[ServiceConfig] = []
	for section in conf.sections():
		if section=='global':
			continue
		services.append(read_service_config(conf, global_config, section))
	return AppConfig(global_config=global_config, services=services)


def db_connect(
    db_path: str,
    *,
    log_db: bool = False,
    connect_timeout: int,
    retry_attempts: int,
    retry_sleep_secs: int,
    logger: logging.LoggerAdapter[logging.Logger],
) -> sqlite3.Connection:
	con = sqlite3.connect(db_path, timeout=connect_timeout)
	if log_db:
		con.set_trace_callback(logger.debug)
	# BEGIN IMMEDIATE can return SQLITE_BUSY. After it succeeds, no other query
	# will return SQLITE_BUSY.
	# Retrying opens the possibility of incorrect event order but it should not
	# happen with normal human level usage.
	# Way around this would be to serialize all events in a single continuously
	# running process. That was not the point of this simple script.
	# 10 retries leaves enough room for scrobble ops to finish and release the
	# db lock.
	for _ in range(retry_attempts):
		try:
			con.execute('BEGIN IMMEDIATE')
			break
		except sqlite3.OperationalError:
			time.sleep(retry_sleep_secs)
	else:
		raise Exception('Could not connect to db.')
	# when multiple status updates arrive one after another, then
	# if there is no blocking mechanism the order of status updates
	# will not be correct
	# Try it out without BEGIN immediate and hold pause-play
	return con


def save_auth_sessions(conf_path: str, sessions: dict[str,
                                                      AuthSession]) -> None:
	if not sessions:
		return
	conf = get_conf(conf_path)
	for name, session in sessions.items():
		conf[name].update({
		    'session_key':
		    session.session_key.reveal().replace('%', '%%'),
		    'username':
		    session.username.replace('%', '%%'),
		})
	with open(conf_path, 'w') as handle:
		conf.write(handle)


def main() -> None:
	defaults = AppDefaults(
	    config_path='~/.config/cmus/cmus_status_scrobbler.ini',
	    db_path='~/.config/cmus/cmus_status_scrobbler.sqlite3',
	    db_connect_timeout=300,
	    db_connect_retry_attempts=10,
	    db_connect_retry_sleep_secs=10,
	    scrobble_batch_size=50,
	    http_user_agent='Mozilla/5.0',
	    http_default_timeout_secs=10.0,
	    http_scrobble_timeout_secs=5.0,
	)
	parser = build_parser(Args, defaults)
	parsed_args, rest = parser.parse_known_args()
	args = Args(**vars(parsed_args))
	conf_path = args.ini
	app_config = build_app_config(
	    get_conf(conf_path),
	    default_db_path=args.db_path,
	    default_log_db=args.log_db,
	)
	setup_logging(args.log_path or app_config.global_config.log_path)
	logger = logging.getLogger('cmus_status_scrobbler')
	base_logger = logging.LoggerAdapter(logger, {'service': '-'})
	if args.auth:
		sessions = {}
		for service_config in app_config.services:
			service_logger = logging.LoggerAdapter(
			    logger,
			    {'service': service_config.name},
			)
			if service_config.session_key is not None:
				print(
				    f'Session key already active for {service_config.name}. Skipping...'
				)
				continue
			http_env = make_http_env(
			    service_config=service_config,
			    defaults=defaults,
			    logger=service_logger,
			)
			try:
				sessions[service_config.name] = http_env.auth()
			except Exception:
				service_logger.exception('Authentication failed.')
		save_auth_sessions(conf_path, sessions)
		return
	status = parse_cmus_status_line(rest, base_logger)
	if args.cur_time is not None:
		status = status._replace(cur_time=args.cur_time)
	with db_connect(
	    app_config.global_config.db_path,
	    log_db=app_config.global_config.log_db,
	    connect_timeout=defaults.db_connect_timeout,
	    retry_attempts=defaults.db_connect_retry_attempts,
	    retry_sleep_secs=defaults.db_connect_retry_sleep_secs,
	    logger=base_logger,
	) as con:
		base_logger.info(repr(status))
		for service_config in app_config.services:
			service_logger = logging.LoggerAdapter(
			    logger,
			    {'service': service_config.name},
			)
			http_env = make_http_env(
			    service_config=service_config,
			    defaults=defaults,
			    logger=service_logger,
			)
			env = make_scrobbling_env(
			    con=con,
			    http_env=http_env,
			    table_name=service_config.name,
			    logger=service_logger,
			)
			run_update_scrobble_state(env, status,
			                          defaults.scrobble_batch_size)
			http_env.send_now_playing(status)


if __name__=='__main__':
	main()
