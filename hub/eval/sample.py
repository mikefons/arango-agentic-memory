"""Draws call sites to map by hand. Uses plain text search only, never the scanner."""
import random, re, subprocess, json, sys
from pathlib import Path
SKIP=re.compile(r'(^|/)(node_modules|tests?|__tests__|__mocks__|e2e|cypress|stories|scripts|fixtures|dist|examples)/|\.(test|spec|stories)\.|/test_|conftest')
def sites(repo,pattern,folders,suffix):
    out=[]
    for p in subprocess.check_output(['git','-C',repo,'ls-files','--',*folders],text=True).splitlines():
        if not p.endswith(suffix) or SKIP.search(p): continue
        for n,l in enumerate((Path(repo)/p).read_text(errors='replace').splitlines(),1):
            if re.search(pattern,l) and not l.strip().startswith(('*','//','#')): out.append((repo,p,n))
    return out
TS=('.ts','.tsx','.js','.jsx')
V=r'\b(get|post|put|patch|delete|request)(<.*>)?\('
strata={
 'plane-web':(sites('plane',r'this\.'+V[2:]+r'|\bfetch\(|axios',['apps/web','apps/admin','apps/space'],TS),25),
 'plane-services':(sites('plane',r'this\.'+V[2:]+r'|\bfetch\(',['packages'],TS),15),
 'plane-live':(sites('plane',r'this\.'+V[2:]+r'|\bfetch\(',['apps/live'],TS),8),
 'plane-mcp':(sites('plane',r'client\.'+V[2:],['apps/mcp'],('.py',)),15),
 'plane-api':(sites('plane',r'(requests|httpx)\.'+V[2:],['apps/api'],('.py',)),5),
 'polar-web':(sites('polar',r'\.(GET|POST|PUT|PATCH|DELETE)\(|\bfetch\(',['clients/apps/web'],TS),35),
 'polar-other':(sites('polar',r'\.(GET|POST|PUT|PATCH|DELETE)\(|\bfetch\(',['clients/apps/app','clients/apps/mcp','clients/apps/orbit','clients/packages','clients/adapters'],TS),15),
 'polar-py':(sites('polar',r'(client|requests|httpx)\.'+V[2:],['server/polar','sdk','dev','lambda'],('.py',)),10),
 'ls-sdk':(sites('label-studio-sdk',r'httpx_client\.(request|stream)\(',['src'],('.py',)),25),
 'ls-legacy':(sites('label-studio-sdk',r'make_request\(|requests\.'+V[2:],['src'],('.py',)),15),
 'ls-web':(sites('label-studio',r'\bfetch\(|callApi\(',['web'],TS),25),
 'ls-server':(sites('label-studio',r'(requests|session)\.'+V[2:]+r'|self\._(get|post|request)\(|ssrf_safe_(get|post)\(',['label_studio'],('.py',)),20),
 'ls-ml':(sites('label-studio-ml-backend',r'requests\.'+V[2:],['label_studio_ml'],('.py',)),5),
}
r=random.Random(20270101); picked=[]
for name,(all_,k) in strata.items():
    s=sorted(r.sample(all_,min(k,len(all_)))); print(name,'sites',len(all_),'sampled',len(s),file=sys.stderr)
    picked+=[{'stratum':name,'size':len(all_),'repo':a,'path':b,'line':c} for a,b,c in s]
json.dump(picked,open('sample.json','w'),indent=1)
for s in picked:
    L=(Path(s['repo'])/s['path']).read_text().splitlines(); n=s['line']
    print(f"## {s['stratum']} {s['path']}:{n}"); print('\n'.join(x.strip()[:150] for x in L[n-1:n+(5 if not s['stratum'].startswith('ls-sdk') else 3)] if x.strip()))
