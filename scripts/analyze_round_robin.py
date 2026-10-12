"""Offline analysis of measured round-robin runs; no network or LS credentials."""
import argparse, hashlib, importlib.util, json, sys
from collections import defaultdict
from pathlib import Path
import numpy as np

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('usl', ROOT/'analyze_usl.py')
usl = importlib.util.module_from_spec(spec); spec.loader.exec_module(usl)


def bootstrap_median(values, seed=20260921):
    if not values: return None
    rng = np.random.default_rng(seed)
    medians = np.median(rng.choice(values, (2000, len(values)), replace=True), axis=1)
    return {'median': float(np.median(values)), 'approximate95Interval': np.quantile(medians, [.025,.975]).tolist(), 'pairs':len(values)}


def analyze(inputs, output, bootstrap=1000, seed=20260921):
    from types import SimpleNamespace
    a=SimpleNamespace(inputs=[Path(p) for p in inputs], output=Path(output), bootstrap=bootstrap)
    a.output.mkdir(parents=True,exist_ok=True)
    reports=[json.loads(path.read_text()) for path in a.inputs]
    assert all(r['method']=='single-limit-USL-round-robin' for r in reports)
    fingerprints={}
    for report in reports:
        for run in report['runs']:
            if not run['complete']: continue
            for survey in run['surveys']:
                key=(run['accountDigest'],str(survey['sid']))
                value=(survey['fingerprint'],survey['sourceFingerprint'])
                assert key not in fingerprints or fingerprints[key]==value, f"Content changed across files: {key[1]}"
                fingerprints[key]=value
    groups=[usl.analyze_group(g,a.bootstrap,seed) for g in usl.load_groups(a.inputs)]
    raw=[]
    for path,report in zip(a.inputs,reports):
        for r in report['runs']:
            before=[s['operationMs'] for s in r['monitorBaseline']]
            during=[s['operationMs'] for s in r['monitorSamples']]
            raw.append(dict(file=path.name,round=r['round'],N=r['N'],seconds=r['durationMs']/1000,
                            phase=report['phase'],complete=r['complete'],sameContent=r['sameContent'],
                            baselineP95Ms=usl.nearest_p95(before),duringP95Ms=usl.nearest_p95(during),
                            samples=len(during),errors=r['metrics']['errors'],peak=r['metrics']['peakInFlight']))
    comparisons=[]
    for phase in sorted({r['phase'] for r in raw}):
        rows=[r for r in raw if r['phase']==phase and r['complete'] and r['sameContent']]
        levels=sorted({r['N'] for r in rows})
        for i, left in enumerate(levels):
            for right in levels[i+1:]:
                pairs=[]; admin_pairs=[]
                for file,round_id in sorted({(r['file'],r['round']) for r in rows}):
                    left_r=[r for r in rows if r['file']==file and r['round']==round_id and r['N']==left]
                    right_r=[r for r in rows if r['file']==file and r['round']==round_id and r['N']==right]
                    if left_r and right_r:
                        l,r=left_r[-1],right_r[-1]
                        pairs.append(r['seconds']-l['seconds'])
                        if l['duringP95Ms'] is not None and r['duringP95Ms'] is not None:
                            admin_pairs.append((r['duringP95Ms']-r['baselineP95Ms'])-(l['duringP95Ms']-l['baselineP95Ms']))
                comparisons.append(dict(phase=phase,leftN=left,rightN=right,rightMinusLeftSeconds=bootstrap_median(pairs, seed),administrativeRightMinusLeftMs=bootstrap_median(admin_pairs, seed)))
    monitoring=[]
    for phase,n in sorted({(r['phase'],r['N']) for r in raw}):
        rows=[r for r in raw if r['phase']==phase and r['N']==n and r['duringP95Ms'] is not None]
        changes=[r['duringP95Ms']-r['baselineP95Ms'] for r in rows]
        monitoring.append(dict(phase=phase,N=n,samples=sum(r['samples'] for r in rows),
                               baselineAdjustedP95ChangeMs=bootstrap_median(changes, seed),runs=rows))
    for g in groups:
        g['policy']='single-N-all-selected-round-robin'
        g['selectedSurveyCount']=g.pop('fixedSurveys')
        for level in g['levels']:level.pop('probeCriterionMet',None)
    result=dict(method='USL fitted exclusively to round-robin measurements',groups=groups,
                pairedComparisons=comparisons,monitoring=monitoring,
                monitoringInterpretation='Per-batch p95 minus own preceding baseline; uncertainty over batches conditional on baseline. No universal no-impact guarantee or arbitrary sample-count acceptance.',
                inputHashes={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in a.inputs},
                interruptedAttemptCounts={p.name:len(r.get('interruptedRuns',[])) for p,r in zip(a.inputs,reports)},
                stopReasons={p.name:r.get('stopReason') for p,r in zip(a.inputs,reports)})
    (a.output/'analysis.json').write_text(json.dumps(result,ensure_ascii=False,indent=2,allow_nan=False))
    import matplotlib;matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    for index,g in enumerate(groups):
        levels=g['levels'];xs=[l['N'] for l in levels]
        phase={'search':'Búsqueda','confirmation':'Comprobación','rr-fit':'Búsqueda','rr-confirmation':'Comprobación'}.get(g['phase'],g['phase'])
        fig,ax=plt.subplots(figsize=(8,4.8),layout='constrained')
        for r in g['runs']:
            if r['completeVerified']:ax.scatter(r['N'],r['seconds'],color='#194b62',alpha=.35,s=28)
        ax.plot(xs,[l['medianSeconds'] for l in levels],'D-',color='#194b62',label='Mediana de las repeticiones')
        ax.set(xlabel='Máximo de solicitudes simultáneas (N)',ylabel='Tiempo de importación del conjunto (segundos)',title='Importación con reparto por turnos · '+phase)
        ax.legend();ax.grid(alpha=.2)
        for suffix in ('png','svg','pdf'):fig.savefig(a.output/f'tiempos-{index}.{suffix}',dpi=170)
        plt.close(fig)
        if g['fit']['status']=='fitted':usl.plot_group({**g, 'phase': 'Reparto por turnos'},a.output/f'usl-{index}')
    summary=[{'phase':g['phase'],'levels':[{'N':l['N'],'seconds':round(l['medianSeconds'],3) if l['medianSeconds'] else None,'batches':l['completeVerifiedBatches'],'errors':l['callErrors']} for l in g['levels']], 'peak':g['fit'].get('peak')} for g in groups]
    (a.output/'summary.json').write_text(json.dumps(summary,indent=2))
    return result

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('inputs',nargs='+',type=Path)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--bootstrap',type=int,default=1000)
    p.add_argument('--seed',type=int,default=20260921)
    a=p.parse_args()
    analyze(a.inputs,a.output,a.bootstrap,a.seed)
    print(a.output/'analysis.json')

if __name__=='__main__': main()
