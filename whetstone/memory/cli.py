"""Minimal command-line front end to the prototype API."""
import argparse
import json
import sqlite3

from .store import Memory, OwnerCapability


def main(argv=None):
    parser = argparse.ArgumentParser(prog='whetstone memory')
    commands = parser.add_subparsers(dest='command', required=True)
    for name,args in {'add':'kind label','link':'src dst rel','recall':'query','why':'',
                      'confirm':'node_id','show':'node_id','correct':'node_id body','retract':'node_id',
                      'purge':'node_id','verify':'','stats':'','log':''}.items():
        sub = commands.add_parser(name)
        sub.add_argument('--json',action='store_true')
        for arg in args.split():
            sub.add_argument(arg)
        if name in ('add','link','correct','retract','purge','confirm'):
            sub.add_argument('--actor', help='non-owner source; omit for local operator')
            sub.add_argument('--reason',required=True)
        if name in ('add','link'):
            sub.add_argument('--evidence',metavar='SOURCE_REF')
        if name=='add':
            sub.add_argument('--body',default='')
            sub.add_argument('--confidence',type=float,default=.6)
            sub.add_argument('--sensitivity',choices=('normal','personal','sensitive'),default='normal')
            sub.add_argument('--alias',dest='aliases',action='append',default=[])
            sub.add_argument('--pinned',action='store_true')
        if name=='recall':
            sub.add_argument('--mode',choices=('fts','graph'),default='fts')
            sub.add_argument('--k',type=int,default=6)
            sub.add_argument('--max-chars',type=int,default=1200)
        if name in ('show','log','why','recall'):
            sub.add_argument('--include-sensitive',action='store_true')
        if name in ('why','recall'):
            sub.add_argument('--session-id')
        if name=='why':
            sub.add_argument('--recall-id')
            sub.add_argument('--node-id')
    opts = vars(parser.parse_args(argv))
    name = opts.pop('command')
    compact = opts.pop('json')
    try:
        owner = OwnerCapability()
        if ('actor' in opts and opts['actor'] is None) or opts.get('include_sensitive'):
            opts['actor'] = owner
        with Memory(owner_capability=owner) as graph:
            method = graph.add_node if name=='add' else getattr(graph,name)
            value = method(**opts)
            if name in ('add','correct'):
                value = {'id':value}
            elif name=='recall':
                value = value.to_dict()
            elif value is None:
                value = {'ok':True}
            print(json.dumps(value,ensure_ascii=False,indent=None if compact else 2))
            return int(name=='verify' and not value['ok'])
    except (ValueError,OSError,sqlite3.Error,RuntimeError) as exc:
        print(json.dumps({'error':str(exc)}))
        return 1
