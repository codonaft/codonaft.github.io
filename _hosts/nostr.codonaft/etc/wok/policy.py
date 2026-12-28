#!/usr/bin/env python3

from collections import defaultdict, deque, OrderedDict
from langdetect import detect_langs, LangDetectException
from pathlib import Path
from time import monotonic
import argparse
import json
import logging
import os
import psutil
import re
import sys
import tomllib


# TODO: jq -ncM '{type: "new", event: input}' <regression_tests.txt | ./_hosts/nostr.codonaft/etc/wok/policy.py -c _hosts/nostr.codonaft/etc/wok/wok.toml

MAX_MENTIONS = 20
MAX_EMOJIS = 3
NO_MENTION_KINDS = set([0, 3, 17, 20, 40, 41, 43, 44, 54, 443, 1984, 1985, 2003, 2004, 5128, 10000, 10001, 10002, 10003, 10004, 10005, 10006, 10007, 10008, 10009, 10011, 10012, 10013, 10015, 10020, 10030, 10050, 10051, 10054, 10063, 10064, 10096, 10154, 10312, 13194, 13534, 15128, 17375, 23194, 23195, 24242, 28935, 28936, 30000, 30002, 30003, 30004, 30005, 30006, 30007, 30008, 30009, 30015, 30017, 30018, 30019, 30020, 30023, 34550, 30000, 30003, 30030, 30040, 30041, 30063, 30267, 30311, 30312, 30313, 30402, 30617, 30618, 30818, 30819, 31922, 31923, 31924, 31925, 34235, 34236, 35128, 38383, 39089, 39092, 39701])
RESTRICTED_KINDS_FOR_ALLOWED_PKS_ONLY = set([1234, 30024, 30078, 30403, 31234])
ALLOWED_KINDS_FOR_EVERYONE = (5, 62)
BANNED_KINDS = (31989, 31990)
BANNED_TAG_PREFIXES = ('airdrop', 'nym-', 'wordle')

MAX_REFERENCED_EVENTS = 127
MAX_BYTES_PER_MIN = 1024 * 1024
MAX_LANG_DETECT_INPUT_BYTES = 4 * 1024

DISALLOWED_URI_SCHEMES = re.compile(
    r"^(?!(?:https?|mailto|lightning|bitcoin|nostr):)"
    r"[A-Za-z][A-Za-z0-9+.-]*:",
    re.IGNORECASE,
)
URIS = re.compile(r'\b[A-Za-z][A-Za-z0-9+.-]*:[^\s<>"\']+')
EMOJIS = re.compile(r'[\U0001F300-\U0001FAFF]')

UPDATE_INTERVAL_MIN = 5

restricted_read_kinds = set()
allowed_pks = set()
muted_pks = set()
blocked_hostnames_pattern = None
referenced_events = OrderedDict()
author_to_deque_of_time_and_event_size = defaultdict(deque)


def main():
    global CONFIG_DIR, ALLOWED_PKS, MUTED_PKS, BLOCKED_HOSTNAMES

    logging.basicConfig(
        level=logging.DEBUG,
        format='%(levelname)s:%(lineno)d: %(message)s',
    )

    logging.info('starting wok write policy filter')
    cmdline = psutil.Process(os.getppid()).cmdline()
    if '/wok' not in cmdline[0]:
        cmdline = sys.argv

    logging.debug(f'cmdline={cmdline}')
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config')
    wok_path = cmdline[0]
    config_path = parser.parse_known_args(cmdline)[0].config

    CONFIG_DIR = Path(config_path).resolve().parent
    ALLOWED_PKS = f'{CONFIG_DIR}/allowed-pks.txt'
    MUTED_PKS = f'{CONFIG_DIR}/muted-pks.txt' # TODO: use wok scan + subscribe to kind 10000 instead for all allowed pks? minus the allowed pks themselves?
    BLOCKED_HOSTNAMES = f'{CONFIG_DIR}/blocked-hostnames.txt'

    logging.debug('initial update')
    last_update = update(0, wok_path, config_path)
    for line in sys.stdin:
        logging.debug('read stdin')
        try:
            logging.debug('parse request')
            request = json.loads(line)
            logging.debug(f'request={request}')
        except json.JSONDecodeError:
            logging.error('invalid JSON')
            continue

        logging.debug('checking request type')
        if request.get('type') != 'new':
            logging.info('unexpected request type')
            continue

        last_update = update(last_update, wok_path, config_path)
        try:
            ev = request['event']
            eid = ev['id']
            pk = ev['pubkey']
            k = ev['kind']
            tags = ev['tags']
            content = ev['content']

            logging.debug('check rules 1')
            allowed_pk = (pk in allowed_pks) or (len(allowed_pks) == 0)
            mentions = set(t[1] for t in tags if len(t) > 1 and t[0] == 'p')
            mentioned = bool(allowed_pks & mentions)

            now = monotonic()
            cutoff = now - 60

            response = {'id': eid}

            def reject(reason):
                logging.debug(f'REJECT event {eid} kind {k} from {pk}', stacklevel=2)
                response['action'] = 'reject'
                response['msg'] = f'blocked: {reason}'

            def accept():
                logging.info(f'ACCEPT event {eid} kind {k} from {pk}', stacklevel=2)
                response['action'] = 'accept'
                if eid in referenced_events:
                    del referenced_events[eid]
                logging.debug('accept handled', stacklevel=2)

            known_referenced_event = (eid in referenced_events) or bool(set(t[1] for t in tags if len(t) > 1 and t[0] == 'a') & referenced_events.keys())
            logging.debug('check rules 2')

            # TODO: detect allowed by d-tag

            def remove_outdated_measurements():
                logging.debug('remove outdated measurements 1')
                for author, history in list(author_to_deque_of_time_and_event_size.items()):
                    while history and history[0][0] <= cutoff:
                        history.popleft()
                    if not history:
                        del author_to_deque_of_time_and_event_size[author]
                logging.debug('remove outdated measurements 2')

            logging.debug('check rules 3')
            transmitted_bytes_per_min = 0
            if (not allowed_pk) and ((k in ALLOWED_KINDS_FOR_EVERYONE) or (k == 1059)):
                logging.debug('check rules 4')
                history = author_to_deque_of_time_and_event_size[pk]
                while history and history[0][0] <= cutoff:
                    history.popleft()
                history.append((now, len(line)))
                transmitted_bytes_per_min = sum(size for _, size in history)
                logging.debug('check rules 5')
            else:
                remove_outdated_measurements()

            logging.debug('check rules 6')
            if DISALLOWED_URI_SCHEMES.search(content):
                reject('disallowed URI scheme')
            elif (transmitted_bytes_per_min > MAX_BYTES_PER_MIN) or (k in BANNED_KINDS) or any(len(t) > 1 and t[1].startswith(BANNED_TAG_PREFIXES) for t in tags):
                reject('no abuse pls')
            elif k in ALLOWED_KINDS_FOR_EVERYONE:
                accept()
            elif (k in (restricted_read_kinds | RESTRICTED_KINDS_FOR_ALLOWED_PKS_ONLY)) and len(mentions) == 0: # FIXME
                reject('restricted event read kinds without p-tags are not supported')
            elif pk in muted_pks:
                reject('muted by admin')
            elif allowed_pk and (k in RESTRICTED_KINDS_FOR_ALLOWED_PKS_ONLY):
                accept()
            elif k in restricted_read_kinds:
                accept()
            elif allowed_pk:
                accept()
                for ref in set(t[1] for t in tags if len(t) > 1 and t[0] in ['a', 'e', 'E', 'q']):
                    allow_event(ref)
                # TODO: spawn req + event? use possible existing t[2] as priority relay?
                # proc.stdin.write('{...}')
                # proc.stdin.close()
            elif known_referenced_event or ((k not in NO_MENTION_KINDS) and mentioned):
                if len(content) < 4:
                    if k in [7, 9734]:
                        accept()
                    else:
                        reject('not on allow-list')
                else:
                    if blocked_hostnames_pattern.search(content):
                        reject('no abuse pls')
                    elif len(mentions) > MAX_MENTIONS:
                        reject('too many mentions')
                    elif len(EMOJIS.findall(content)) > MAX_EMOJIS:
                        # TODO: use ratio of emojis per content length as limit
                        reject('probably too emojinal')
                    else:
                        # TODO: detect spam wave and temporary enhance checking with WoT and https://github.com/nogringo/nostr-allowlist
                        # TODO: allow receiving events that shared somebody from 2-level WoT?
                        text_only = EMOJIS.sub('', URIS.sub('', content[:MAX_LANG_DETECT_INPUT_BYTES])).strip()
                        if len(text_only) == 0:
                            accept()
                        else:
                            try:
                                detected = detect_langs(text_only)
                                threshold = len(text_only) < 7 and 0.4 or 0.8
                                logging.info(f'detected {detected}')
                                if any(i.prob > threshold for i in detected):
                                    accept()
                                else:
                                    reject('probably not text')
                            except LangDetectException:
                                reject('probably not text')
            else:
                reject('not on allow-list')
        except Exception as e:
            logging.info(f'failed to parse request {line.strip()}: {e}', stacklevel=2)
            reject('internal policy error')

        logging.debug(f'write response {response}')
        print(json.dumps(response), flush=True)

        logging.debug('flush log')
        logging.getLogger().handlers[0].flush()
        logging.debug('waiting next message')

    logging.debug('nothing to read')


def update(last_update, wok_path, config_path):
    global blocked_hostnames_pattern

    logging.debug('update')

    now = monotonic()
    if now - last_update < UPDATE_INTERVAL_MIN * 60:
        return last_update

    with open(config_path, 'rb') as f:
        config = tomllib.load(f)
        value = set(config['relay']['auth']['restricted_read_kinds']) - RESTRICTED_KINDS_FOR_ALLOWED_PKS_ONLY
        restricted_read_kinds.clear()
        restricted_read_kinds.update(value)

    blocked_hostnames = set(re.escape(i.strip()) for i in open(BLOCKED_HOSTNAMES).readlines() if i.strip())
    blocked_hostnames_or = '|'.join(blocked_hostnames)
    blocked_hostnames_pattern = re.compile(rf'(?<!\S)\S*(?:{blocked_hostnames_or})\S*(?!\S)', re.IGNORECASE)

    parse_pks(allowed_pks, ALLOWED_PKS)
    parse_pks(muted_pks, MUTED_PKS) # TODO: use banpubkey when NIP-86 will be ready
    logging.info(f'currently allowed {len(allowed_pks)} npubs')
    logging.info(f'currently muted {len(muted_pks)} npubs')
    logging.info(f'currently blocked {len(blocked_hostnames)} hostnames')

    # TODO: subprocess.Popen([wok_path, 'delete', ...], stdin=subprocess.PIPE, stdout=sys.stderr, start_new_session=True)
    # - events by muted authors
    # - scan largest of the oldest restricted_read_kinds events that aren't allowed by author/mention && len(muted_pks) > 0 && diskspace < 2 * database.min_free_disk_bytes

    return now


def allow_event(ref):
    logging.info(f'allow referenced event {ref}')
    if len(referenced_events) >= MAX_REFERENCED_EVENTS:
        referenced_events.popitem(last=False)
    referenced_events[ref] = None


def parse_pks(output, path):
    try:
        with open(path, 'r') as f:
            value = set(i.strip() for i in f.readlines() if i.strip())
            output.clear()
            output.update(value)
    except Exception as e:
        logging.info(f'cannot parse {path}: {e}')


if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        logging.error(f'fatal error: {e}')
    logging.info('exiting')
    logging.shutdown()
