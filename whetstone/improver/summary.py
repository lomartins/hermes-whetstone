"""Local Portuguese summary of new ledger events. This module never publishes."""

import argparse
import re
from pathlib import Path

from ._private import atomic_json, data_home, locked, read_json
from .proposals import Ledger

LABELS = {
    'measuring': 'aplicado; medição em andamento', 'improved': 'melhorou', 'reverted': 'revertido',
    'rollback_failed': 'reversão falhou', 'no_effect': 'sem efeito',
}


def _one_line(value, limit=180):
    return re.sub(r'[\x00-\x1f\x7f]+', ' ', str(value)).strip()[:limit]


def summarize(home: Path | None = None, *, advance: bool = True) -> str:
    home = Path(home if home is not None else data_home())
    with locked(home, 'summary.lock'):
        path = home / 'summary_cursor.json'
        try:
            cursor = read_json(path)['seq']
            if type(cursor) is not int or cursor < 0:
                raise ValueError('invalid summary cursor')
        except FileNotFoundError:
            cursor = 0
        state = Ledger(home).load()
        changes, questions = [], []
        last = cursor
        window = [event for event in state['events'] if event['seq'] > cursor]
        outcomes = {event['proposal_id']: event['seq'] for event in window if event['kind'] in LABELS}
        for event in window:
            last = event['seq']
            kind = event['kind']
            if kind in LABELS and outcomes.get(event['proposal_id']) == event['seq']:
                p = state['proposals'][str(event['proposal_id'])]
                evidence = ', '.join(_one_line(ref, 45) for ref in p['evidence'][:4])
                if len(p['evidence']) > 4:
                    evidence += f' (+{len(p["evidence"])-4})'
                measurement = (f' {_one_line(p["metric"])}: {event["before"]} → {event["after"]}.'
                               if event.get('after') is not None else '')
                changes.append(f'- Nível {p["risk_tier"]}: {_one_line(p["problem"])} — {LABELS[kind]}.{measurement}\n'
                               f'  Por quê: {_one_line(p["expected_effect"])}. Evidência: {evidence}. '
                               f'Como desfazer: {_one_line(p["rollback"])}.')
            elif kind == 'tier3_question':
                if event.get('alternative') is None and 'problem' in event:
                    evidence = ', '.join(_one_line(ref, 45) for ref in event['evidence'][:4])
                    changes.append(f'- Nível 0: diagnóstico local em vez da ação irreversível ({_one_line(event["problem"])}). '
                                   f'Por quê: preservar os dados e as proteções. Evidência: {evidence}. '
                                   'Como desfazer: nenhuma alteração foi aplicada.')
                questions.append('- ' + _one_line(event['question']))
            elif kind == 'digest':
                changes.append(f'- Nível 0: diagnóstico atualizado ({event["message_rows"]} novos registros; '
                               f'{event["complete_turns"]} turnos medidos). Por quê: acompanhar o desempenho. '
                               'Evidência: contagens do histórico. Como desfazer: nenhuma mudança no Hermes.')
        if advance and last != cursor:
            atomic_json(path, {'seq': last})
    if not (changes or questions):
        return ''
    return '\n\n'.join(part for part in ('Mudanças\n' + '\n'.join(changes) if changes else '',
                                          'Perguntas em aberto\n' + '\n'.join(dict.fromkeys(questions)) if questions else '') if part)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--peek', action='store_true', help='Do not advance the private summary cursor')
    args = parser.parse_args(argv)
    text = summarize(advance=not args.peek)
    if text:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
