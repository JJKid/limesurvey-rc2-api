"""Two explicit steps: prepare an inspectable plan, then run search/confirmation/plots.

Nothing contacts LimeSurvey on import, --help, or offline analysis.
"""
import argparse
import asyncio
import getpass
import hashlib
import json
import logging
import os
import shlex
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core.account_identity import account_cache_id
from scripts.select_calibration_sample import select_from_censuses


def save(path, value):
    temp = path.with_suffix('.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n')
    temp.replace(path)


def code_hash():
    digest = hashlib.sha256()
    files = list(ROOT.glob('*.py')) + list(ROOT.glob('*requirements*.txt')) + list(ROOT.glob('constraints.txt'))
    for folder in ('core', 'services', 'repositories', 'infrastructure', 'schemas', 'models', 'scripts'):
        files.extend(p for p in (ROOT/folder).rglob('*') if p.suffix in ('.py', '.js', '.json'))
    for path in sorted(files):
        digest.update(str(path.relative_to(ROOT)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def validate_settings(args):
    if not 0 < args.search_percent < 100:
        raise ValueError('El porcentaje de búsqueda debe estar entre 0 y 100')
    if len(set(args.levels)) < 4 or len(set(args.levels)) != len(args.levels) or min(args.levels) < 1:
        raise ValueError('Defina al menos cuatro niveles N positivos y distintos')
    if getattr(args, 'max_n', None) is not None and args.max_n < max(args.levels):
        raise ValueError('--max-n debe ser igual o mayor que todos los niveles iniciales')
    if min(args.rounds, args.confirmation_rounds) < 3:
        raise ValueError('Este protocolo requiere al menos tres repeticiones por fase')
    if args.inventory_limit < 1 or not 0 < args.survey_timeout < float('inf'):
        raise ValueError('El límite inicial y el tiempo máximo deben ser positivos y finitos')
    url = urlsplit(args.url)
    if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password or url.query or url.fragment:
        raise ValueError('Use una URL HTTP(S) sin credenciales, consulta ni fragmento')
    if not url.path.endswith('/admin/remotecontrol'):
        raise ValueError('El monitor actual requiere la ruta /admin/remotecontrol')


def prepare(args):
    validate_settings(args)
    folder = args.output.resolve()
    if (folder/'plan.json').exists():
        raise ValueError('Ya existe un plan; use otra carpeta para no sobrescribirlo')
    folder.mkdir(parents=True, exist_ok=True)
    os.environ['LS_SURVEY_LOAD_TIMEOUT_SECONDS'] = str(args.survey_timeout)
    inputs = args.census
    if not inputs:
        from scripts.census_calibration import census
        census_path = folder/'inventory.json'
        if census_path.exists():
            raise ValueError('Existe un inventario; revíselo y prepare con --census, sin sobrescribirlo')
        print('1/2 Inventario: consulta y validación de encuestas, sin guardar formularios ni respuestas.', flush=True)
        asyncio.run(census(SimpleNamespace(url=args.url, username=args.username, output=census_path,
                                          limit=args.inventory_limit, surveys=None), getpass.getpass('Contraseña LimeSurvey: ')))
        inputs = [census_path]
    selection = select_from_censuses(inputs, search_percent=args.search_percent, seed=args.seed)
    expected = account_cache_id(SimpleNamespace(url=args.url, username=args.username))
    if selection['accountDigest'] != expected:
        raise ValueError('El inventario no pertenece a la URL y cuenta indicadas')
    source_errors = {'SurveyStructureContractError', 'SurveyStructureSourceError', 'SurveyGroupsNotFoundError'}
    if any(e['status'] == 'skipped' or e['reason'] not in source_errors for e in selection['excluded']):
        raise ValueError('El inventario tiene encuestas pendientes o consultas fallidas; complete el inventario antes de seleccionar')
    plan = dict(schema='proportional-round-robin-v1', url=args.url, username=args.username,
                codeHash=code_hash(), selection=selection, seed=args.seed, levels=sorted(args.levels),
                maxN=getattr(args, 'max_n', None),
                searchRounds=args.rounds, confirmationRounds=args.confirmation_rounds,
                surveyTimeoutSeconds=args.survey_timeout, inventoryLimit=args.inventory_limit,
                candidateRule='minimum-median-and-immediate-measured-neighbours; exact-tie-smaller-N',
                boundaryRule='with-maxN: add-one-level-at-boundary-spacing-within-1..maxN; repeat-all-levels-in-new-stage; otherwise-stop',
                monitorRule='existing-runner: 100 prior listings; listing during load; stop on unavailable listing or sustained slowdown',
                scope='adapter-download-normalize-validate; no form/response writes; no production configuration update')
    save(folder/'plan.json', plan)
    s = selection
    lines = ['# Plan de calibración', '',
             f"Servidor: {args.url}. Cuenta: {args.username}.", '',
             f"Encuestas revisadas: {s['reviewedCount']}; procesables: {s['populationCount']}; excluidas: {len(s['excluded'])}.",
             f"Búsqueda: {len(s['training'])} ({s['actualSearchPercent']:.2f} %); comprobación: {len(s['holdout'])}.",
             f"Porcentaje solicitado: {args.search_percent} %. Semilla: {args.seed}.", '',
             '| Grupo por tamaño | Preguntas y subpreguntas | Total | Búsqueda | Comprobación |',
             '| --- | --- | ---: | ---: | ---: |']
    for i, group in enumerate(s['strata'], 1):
        lines.append(f"| {i} | {group['minQuestions']}–{group['maxQuestions']} | {group['count']} | {group['searchCount']} | {group['confirmationCount']} |")
    lines += ['', f"Tipos ausentes de la búsqueda: {', '.join(s['missingTypes']) or 'ninguno'}. No se sustituyen encuestas para ocultar esta diferencia.",
              '', f"N a comparar: {plan['levels']}; {args.rounds} repeticiones por N ({len(plan['levels']) * args.rounds} conjuntos completos). Comprobación: {args.confirmation_rounds} repeticiones por cada uno de los tres candidatos.",
              'Candidatos: menor tiempo mediano y niveles medidos inmediatamente anterior y posterior.',
              (f'Ampliación automática entre N=1 y N={args.max_n}: si gana un extremo, añade un nivel con la separación de ese extremo y vuelve a comparar todos. Al alcanzar el límite, avisa y termina.'
               if getattr(args, 'max_n', None) is not None else 'Sin ampliación automática: si gana un extremo, conserva lo medido y pide revisar el rango. Active --max-n al preparar para permitirla.'),
              f'Tiempo máximo por encuesta: {args.survey_timeout} s, incluyendo espera. Igual en todas las fases.',
              'Cada repetición cambia el orden con la semilla guardada. Los reintentos cuentan en el tiempo.',
              'El monitor mide 100 listados previos y continúa durante la carga. Pausa si falla el listado o cinco mediciones seguidas superan la referencia máxima previa.',
              'La selección por grupos conserva distintos tamaños; el porcentaje reparte encuestas entre búsqueda y comprobación.', '',
              '## Identificadores', '',
              'Búsqueda: ' + ', '.join(str(r['sid']) for r in s['training']), '',
              'Comprobación: ' + ', '.join(str(r['sid']) for r in s['holdout']), '',
              'Los diagnósticos, características y datos para detectar cambios de contenido están en plan.json.', '',
              'Este Markdown resume el JSON; no es otra configuración. Tras revisarlo, ejecutar:', '',
              '```bash', f'python scripts/calibration.py run {shlex.quote(str(folder / "plan.json"))}', '```']
    (folder/'plan.md').write_text('\n'.join(lines) + '\n')
    print(f"2/2 Plan: {folder/'plan.md'}\nBúsqueda: {len(s['training'])}; comprobación: {len(s['holdout'])}; N: {plan['levels']}")
    return 0


def candidates(analysis, levels, rounds):
    if len(analysis['groups']) != 1:
        raise ValueError('Se esperaba una sola fase, cuenta y conjunto de encuestas')
    measured = analysis['groups'][0]['levels']
    if {r['N'] for r in measured} != set(levels) or any(
            r['completeVerifiedBatches'] != rounds for r in measured):
        raise ValueError('Faltan repeticiones completas con contenido verificado')
    for n in levels:
        completed = [r['round'] for r in analysis['groups'][0]['runs'] if r['N'] == n and r['completeVerified']]
        if sorted(completed) != list(range(1, rounds+1)):
            raise ValueError('Faltan repeticiones distintas por nivel; no se sustituyen por intentos duplicados')
    best = min(measured, key=lambda r: (r['medianSeconds'], r['N']))['N']
    ordered = sorted(levels)
    index = ordered.index(best)
    if index in (0, len(ordered)-1):
        return dict(bestObservedN=best, levels=[], status='extend-range', boundary='lower' if index == 0 else 'upper')
    return dict(bestObservedN=best, levels=ordered[index-1:index+2], status='ready')


def speed_result(analysis):
    levels = analysis['groups'][0]['levels']
    best = min(levels, key=lambda r: (r['medianSeconds'], r['N']))['N']
    comparisons = []
    for pair in analysis['pairedComparisons']:
        if best not in (pair['leftN'], pair['rightN']):
            continue
        bounds = pair['rightMinusLeftSeconds']['approximate95Interval']
        comparisons.append(bounds[0] > 0 if best == pair['leftN'] else bounds[1] < 0)
    return dict(fastestObservedN=best, advantageConfirmed=len(comparisons) == len(levels)-1 and all(comparisons),
                qualification='Paired approximate intervals; no universal optimum or all-user impact guarantee. No automatic deployment.')


def extend_levels(levels, boundary, max_n):
    """One new point; repeat the existing points alongside it, without pooling stages."""
    if max_n is None:
        return None
    ordered = sorted(levels)
    new = (min(max_n, ordered[-1] + ordered[-1] - ordered[-2]) if boundary == 'upper'
           else max(1, ordered[0] - (ordered[1] - ordered[0])))
    return sorted([*ordered, new]) if new not in ordered else None


def phase_complete(path, plan, phase, ids, levels, rounds):
    if not path.exists():
        return False
    report = json.loads(path.read_text())
    if (report['surveys'] != ids or report['requestedLevels'] != levels or
            report['requestedRounds'] != rounds or report['seed'] != plan['seed'] or report['phase'] != phase):
        raise ValueError('El resultado existente corresponde a otro plan')
    if any(r.get('accountDigest') != plan['selection']['accountDigest'] for r in report['runs']):
        raise ValueError('El resultado existente corresponde a otra cuenta')
    completed = {(r['round'], r['N']) for r in report['runs'] if r['complete'] and r['sameContent']}
    return not report.get('stopReason') and completed == {(r, n) for r in range(1, rounds+1) for n in levels}


def execute(args):
    path = args.plan.resolve()
    plan = json.loads(path.read_text())
    if plan['schema'] != 'proportional-round-robin-v1' or plan['codeHash'] != code_hash():
        raise ValueError('La versión del código cambió: use la misma versión del plan o prepare otra campaña')
    max_n = plan.get('maxN')
    if max_n is not None and (type(max_n) is not int or max_n < max(plan['levels'])):
        raise ValueError('maxN debe ser un entero igual o mayor que los niveles iniciales')
    binding = path.parent/'execution-plan.sha256'
    plan_hash = hashlib.sha256(path.read_bytes()).hexdigest()
    if binding.exists() and binding.read_text().strip() != plan_hash:
        raise ValueError('El plan cambió después de iniciar; no se mezclan resultados con otro porcentaje, tiempo máximo o regla')
    os.environ['LS_SURVEY_LOAD_TIMEOUT_SECONDS'] = str(plan['surveyTimeoutSeconds'])
    # Import plotting dependencies before making any requests; no automatic installation.
    from scripts.analyze_round_robin import analyze
    from scripts.calibrate_round_robin import run
    if not binding.exists():
        binding.write_text(plan_hash + '\n')
    folder = path.parent
    password = None
    content = {}
    stages = []

    def measure(phase, ids, levels, rounds):
        nonlocal password
        output = folder/f'{phase}.json'
        print(f'{phase}: {len(ids)} encuestas; N={levels}; {rounds} repeticiones.', flush=True)
        if phase_complete(output, plan, phase, ids, levels, rounds):
            print('Mediciones completas conservadas; sólo se reproduce el análisis.', flush=True)
        else:
            if password is None:
                password = getpass.getpass('Contraseña LimeSurvey: ')
            status = asyncio.run(run(SimpleNamespace(url=plan['url'], username=plan['username'], surveys=ids,
                    levels=levels, rounds=rounds, phase=phase, seed=plan['seed'], output=output,
                    resume=output.exists()), password))
            if status:
                print('Ejecución pausada. Los datos quedan guardados; reanude con el mismo comando.', flush=True)
                return None
        report = json.loads(output.read_text())
        for run_result in report['runs']:
            if run_result['complete']:
                for survey in run_result['surveys']:
                    sid = str(survey['sid'])
                    value = (survey['sourceFingerprint'], survey['fingerprint'])
                    if content.setdefault(sid, value) != value:
                        raise ValueError(f'Cambió el contenido de la encuesta {sid} entre etapas; se conservan los registros')
        result = analyze([output], folder/f'analysis-{phase}', seed=plan['seed'])
        stages.append((phase, result))
        return result

    def compare(phase, ids, levels, rounds):
        extension = 0
        while True:
            name = phase if extension == 0 else f'{phase}-extension-{extension}'
            measured = measure(name, ids, levels, rounds)
            if measured is None:
                return None, None
            choice = candidates(measured, levels, rounds)
            choice.update(phase=name, measuredLevels=levels, maxN=max_n)
            save(folder/'candidates.json', choice)
            if choice['status'] == 'ready':
                return measured, choice
            following = extend_levels(levels, choice['boundary'], max_n)
            if following is None:
                choice['stopReason'] = 'automatic-extension-disabled' if max_n is None else 'configured-boundary-reached'
                save(folder/'candidates.json', choice)
                print(f"N={choice['bestObservedN']} fue el más rápido y está en el extremo {choice['boundary']}. No se amplía más; revise candidates.json.", flush=True)
                return measured, choice
            print(f'Ampliación: se compararán N={following}, sin superar {max_n}. Los resultados anteriores se conservan.', flush=True)
            levels = following
            extension += 1

    selection = plan['selection']
    search, choice = compare('search', [int(r['sid']) for r in selection['training']], plan['levels'], plan['searchRounds'])
    if search is None:
        return 1
    if choice['status'] == 'extend-range':
        save(folder/'result.json', dict(status='search-boundary', fastestObservedN=choice['bestObservedN'],
             needsFurtherSearch=True, advantageConfirmed=False, maxN=max_n, stopReason=choice['stopReason']))
        (folder/'result.md').write_text(f"# Resultado de la calibración\n\nN={choice['bestObservedN']} tuvo el menor tiempo mediano, en el extremo {choice['boundary']}.\nNo se inició la comprobación: revise el rango autorizado y los resultados antes de continuar.\nNo se cambió la configuración permanente.\n")
        return 2
    print(f"Candidatos: {choice['levels']}; menor mediana observada en N={choice['bestObservedN']}. Regla: ese nivel y sus vecinos.", flush=True)
    confirmation, confirmed = compare('confirmation', [int(r['sid']) for r in selection['holdout']], choice['levels'], plan['confirmationRounds'])
    if confirmation is None:
        return 1
    result = speed_result(confirmation)
    result['candidateBoundary'] = confirmed['status'] == 'extend-range'
    result['needsFurtherSearch'] = result['candidateBoundary']
    result['maxN'] = max_n
    result['stages'] = [name for name, _ in stages]
    result['stopReason'] = confirmed.get('stopReason')
    save(folder/'result.json', result)
    text = ['# Resultado de la calibración', '',
            f"Menor tiempo mediano observado: N={result['fastestObservedN']}.",
            f"Ventaja frente a todos los demás candidatos según los intervalos pareados: {'confirmada' if result['advantageConfirmed'] else 'no concluyente'}.",
            f"Mejor candidato en el extremo de la comprobación: {'sí; requiere ampliar la comparación' if result['candidateBoundary'] else 'no'}.", '',
            '| Fase | N | Tiempo mediano (s) | Intentos de consulta con error |', '| --- | ---: | ---: | ---: |']
    for label, analysis in stages:
        for row in analysis['groups'][0]['levels']:
            text.append(f"| {label.replace('search', 'Búsqueda').replace('confirmation', 'Comprobación').replace('-extension-', ', ampliación ')} | {row['N']} | {row['medianSeconds']:.3f} | {row['callErrors']} |")
    text += ['', 'Cada etapa tiene su archivo de mediciones y carpeta analysis- con tiempos, gráficas, intervalos y cambios del tiempo del listado. Las ampliaciones no sustituyen los resultados anteriores.',
             'El resultado corresponde al adaptador y a estas encuestas. La operación observada no representa a todos los usuarios.',
             'No se modifica la configuración permanente. El máximo de USL es una estimación; no sustituye la comprobación.']
    (folder/'result.md').write_text('\n'.join(text) + '\n')
    print(f"Resultado: {folder/'result.md'}")
    return 2 if result['needsFurtherSearch'] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare', help='Inventario y plan legible; todavía no busca el mejor N')
    p.add_argument('--url', required=True)
    p.add_argument('--username', required=True)
    p.add_argument('--search-percent', type=float, required=True, help='Porcentaje explícito del presupuesto de búsqueda; el resto comprueba')
    p.add_argument('--levels', type=int, nargs='+', required=True)
    p.add_argument('--max-n', type=int, help='Activa ampliación automática hasta este N; mínimo N=1. No cambia la configuración permanente.')
    p.add_argument('--inventory-limit', type=int, default=4)
    p.add_argument('--rounds', type=int, default=4)
    p.add_argument('--confirmation-rounds', type=int, default=6)
    p.add_argument('--seed', type=int, default=20260921)
    p.add_argument('--survey-timeout', type=float, default=120)
    p.add_argument('--census', type=Path, nargs='+', help='Reutilizar inventarios completos: preparación sin red')
    p.add_argument('--output', type=Path, required=True)
    p.set_defaults(action=prepare)
    r = sub.add_parser('run', help='Búsqueda, candidatos, comprobación y gráficas; reanuda con la misma orden')
    r.add_argument('plan', type=Path)
    r.set_defaults(action=execute)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    try:
        return args.action(args)
    except (ValueError, ImportError) as error:
        parser.exit(1, f'{error}\n')


if __name__ == '__main__':
    sys.exit(main())
