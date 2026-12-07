#!/usr/bin/env python3

from collections import defaultdict, deque, OrderedDict
from time import monotonic
import argparse
import json
import os
import psutil
import re
import sys
import tomllib


CONFIG_DIR = '/etc/wok'
ALLOWED_PKS = f'{CONFIG_DIR}/allowed-pks.txt'
MUTED_PKS = f'{CONFIG_DIR}/muted-pks.txt' # TODO: use wok scan + subscribe to kind 10000 instead for all allowed pks? minus the allowed pks themselves?
BLOCKED_HOSTNAMES = f'{CONFIG_DIR}/blocked-hostnames.txt'
MAX_MENTIONS = 20
MAX_EMOJIS = 3
NO_MENTION_KINDS = set([0, 3, 17, 20, 40, 41, 43, 44, 54, 443, 1984, 1985, 2003, 2004, 5128, 10000, 10001, 10002, 10003, 10004, 10005, 10006, 10007, 10008, 10009, 10011, 10012, 10013, 10015, 10020, 10030, 10050, 10051, 10054, 10063, 10064, 10096, 10154, 10312, 13194, 13534, 15128, 17375, 23194, 23195, 24242, 28935, 28936, 30000, 30002, 30003, 30004, 30005, 30006, 30007, 30008, 30009, 30015, 30017, 30018, 30019, 30020, 30023, 34550, 30000, 30003, 30030, 30040, 30041, 30063, 30267, 30311, 30312, 30313, 30402, 30617, 30618, 30818, 30819, 31922, 31923, 31924, 31925, 34235, 34236, 35128, 38383, 39089, 39092, 39701])
MAX_REFERENCED_EVENTS = 127
MAX_BYTES_PER_MIN = 1024 * 1024
RESTRICTED_KINDS_FOR_ALLOWED_PKS_ONLY = set([1234, 30024, 30078, 30403, 31234])
ALLOWED_KINDS_FOR_EVERYONE = set([5, 62])
UPDATE_INTERVAL_MIN = 5

restricted_read_kinds = set()
allowed_pks = set()
muted_pks = set()
blocked_hostnames_pattern = None
referenced_events = OrderedDict()
author_to_deque_of_time_and_event_size = defaultdict(deque)


def main():
    print('starting wok write policy filter', file=sys.stderr)
    cmdline = psutil.Process(os.getppid()).cmdline()
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config')
    wok_path = cmdline[0]
    config_path = parser.parse_known_args(cmdline)[0].config

    last_update = update(0, wok_path, config_path)
    for line in sys.stdin:
        try:
            request = json.loads(line)
        except json.JSONDecodeError:
            print('invalid JSON', file=sys.stderr)
            continue

        if request.get('type') != 'new':
            print('unexpected request type', file=sys.stderr)
            continue

        last_update = update(last_update, wok_path, config_path)
        try:
            ev = request['event']
            eid = ev['id']
            pk = ev['pubkey']
            k = ev['kind']
            tags = ev['tags']
            content = ev['content']

            allowed_pk = (pk in allowed_pks) or (len(allowed_pks) == 0)
            mentions = set(t[1] for t in tags if len(t) > 1 and t[0] == 'p')
            mentioned = bool(allowed_pks & mentions)

            now = monotonic()
            cutoff = now - 60

            response = {'id': eid}

            def reject(reason):
                response['action'] = 'reject'
                response['msg'] = f'blocked: {reason}'

            def accept():
                print('accept event', eid, 'kind', k, file=sys.stderr)
                response['action'] = 'accept'
                if eid in referenced_events:
                    del referenced_events[eid]

            known_referenced_event = (eid in referenced_events) or bool(set(t[1] for t in tags if len(t) > 1 and t[0] == 'a') & referenced_events.keys())

            # TODO: detect allowed by d-tag

            def remove_outdated_measurements():
                for author, history in list(author_to_deque_of_time_and_event_size.items()):
                    while history and history[0][0] <= cutoff:
                        history.popleft()
                    if not history:
                        del author_to_deque_of_time_and_event_size[author]

            transmitted_bytes_per_min = 0
            if (not allowed_pk) and ((k in ALLOWED_KINDS_FOR_EVERYONE) or (k == 1059)):
                history = author_to_deque_of_time_and_event_size[pk]
                while history and history[0][0] <= cutoff:
                    history.popleft()
                history.append((now, len(line)))
                transmitted_bytes_per_min = sum(size for _, size in history)
            else:
                remove_outdated_measurements()

            if (transmitted_bytes_per_min > MAX_BYTES_PER_MIN) or (k in [31989, 31990]) or (['k', 'nym-sync'] in tags) or (['t', 'nym-vouches'] in tags) or (['t', 'nym-presence'] in tags):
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
                if blocked_hostnames_pattern.search(content):
                    reject('no abuse pls')
                elif len(mentions) > MAX_MENTIONS:
                    reject('too many mentions')
                elif sum('\U0001F300' <= c <= '\U0001FAFF' for c in content) > MAX_EMOJIS:
                    reject('too emojinal')
                else:
                    accept()
            else:
                reject('not on allow-list')
        except Exception as e:
            print(f'failed to parse request {line.strip()}: {e}', file=sys.stderr)
            reject('internal policy error')

        print(json.dumps(response), flush=True)


def update(last_update, wok_path, config_path):
    global blocked_hostnames_pattern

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
    blocked_hostnames_pattern = re.compile(rf'(?<!\S)\S*(?:{blocked_hostnames_or})\S*(?!\S)')

    parse_pks(allowed_pks, ALLOWED_PKS)
    parse_pks(muted_pks, MUTED_PKS) # TODO: use banpubkey when NIP-86 will be ready
    print('currently allowed', len(allowed_pks), 'npubs', file=sys.stderr)
    print('currently muted', len(muted_pks), 'npubs', file=sys.stderr)
    print('currently blocked', len(blocked_hostnames), 'hostnames', file=sys.stderr)

    # TODO: subprocess.Popen([wok_path, 'delete', ...], stdin=subprocess.PIPE, stdout=sys.stderr, start_new_session=True)
    # - events by muted authors
    # - scan largest of the oldest restricted_read_kinds events that aren't allowed by author/mention && len(muted_pks) > 0 && diskspace < 2 * database.min_free_disk_bytes

    return now


def allow_event(ref):
    print('allow referenced event', ref, file=sys.stderr)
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
        print(f'cannot parse {path}: {e}', file=sys.stderr)


if __name__ == '__main__':
    main()
