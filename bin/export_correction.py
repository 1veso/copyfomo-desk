"""Read-only, compact reproducible correction evidence export. No fixture insertion."""
import sys,json,datetime,sqlite3,hashlib
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from desk import db,config,leaders,evaluation,trace
from desk.util import now
root=Path(config.ROOT); dest=root/'evidence';dest.mkdir(exist_ok=True)
def save(n,d): (dest/n).write_text(json.dumps(d,indent=2,default=str))
def rows(c,q,args=()):return [dict(r) for r in c.execute(q,args)]
c=db.connect();t=now()
summary={'captured_at':datetime.datetime.fromtimestamp(t,ZoneInfo('Europe/Berlin')).isoformat(),'mode':config.MODE,'live_status':config.LIVE_EXECUTION_STATUS,'rules_version':config.RULES_VERSION,'key_present_only':bool(__import__('os').environ.get('XAI_API_KEY')),'trial':evaluation.original_qualification(c),'comparison':evaluation.compare(c),'health':evaluation.component_status(c)}
save('config-current.json',{'version':config.RULES_VERSION,'rules':config.RULES})
wallets={r['wallet']:r['label'] for r in c.execute('SELECT wallet,label FROM wallet_history')}
for w in leaders.active_selection(c).get('watch',[]) if leaders.active_selection(c) else []:wallets[w['wallet']]=w['label']
for r in c.execute("SELECT wallet FROM watch_cursor"):
 if r['wallet'] not in wallets:
  label=c.execute("SELECT label FROM leader_stats WHERE wallet=? ORDER BY computed_at DESC LIMIT 1",(r['wallet'],)).fetchone()
  wallets[r['wallet']]=label['label'] if label else r['wallet']
cov=[]
for w,label in wallets.items():
 x=leaders.coverage(c,w);x['label']=label
 # Qualification read uses no invented prices: missing required price remains UNKNOWN.
 st,stats,reasons,missing=leaders.qualify(c,w,0)
 x.update(qualification=st,reasons=reasons,missing=missing)
 cov.append(x)
save('wallet-coverage.json',cov)
lines=['# Qualification / coverage (snapshot '+summary['captured_at']+')','', 'Counts include retained anchored historical windows; these are NOT proof of a current complete 7d window. Fetch cursor may advance only after durable signature logging; decode backlog is explicit.','', '|Wallet|Qualification|Pages|Signatures paged|Oldest CET|Decoded|Swaps/Buys/Sells|Pending / errors|Catch-up|','|---|---|---:|---:|---|---:|---|---|---|']
for x in cov:
 h=x.get('history_window',{});a=x['history'];l=x['live'];ts=h.get('oldest_covered');old=datetime.datetime.fromtimestamp(ts,ZoneInfo('Europe/Berlin')).isoformat() if ts else 'not fetched'
 lines.append(f"|{x['label']} (`{x['wallet']}`)|{x['qualification']}|{h.get('pages',0)}|{h.get('sigs_paged',0)}|{old}|{a['decoded']}|{a['verified_swaps']}/{a['buys']}/{a['sells']}|{a['pending']}/{a['decode_errors']}|{x.get('cursor',{}).get('catchup_status','not initialized')}|")

lines += ['', '## Per-wallet missing evidence / limiting conditions']
for x in cov:
 h=x.get('history_window',{})
 lines.append('### '+x['label'])
 lines.append('Missing: '+ '; '.join(x['missing'])+'; last error: '+str(h.get('last_error'))+'; stop: '+str(h.get('stop_reason')))
(dest/'qualification-coverage.md').write_text('\n'.join(lines))
save('trial-provenance.json',{'windows':rows(c,'SELECT * FROM eval_windows'),'selections':rows(c,'SELECT version,source,status,classification,rules_version,published_at,expires_at,leaders_json,watch_json FROM selections'),'comparison':evaluation.compare(c)})
save('runtime-current.json',summary)
e=c.execute("SELECT id FROM events WHERE source='solana_rpc' AND id IN (SELECT event_id FROM decisions WHERE verdict IN ('SKIP','BLOCKED')) ORDER BY id DESC LIMIT 1").fetchone()
if e:save('real-event-trace.json',trace.trace(c,e['id']))
ledger={'integrity_check':[r[0] for r in c.execute('PRAGMA integrity_check')],'foreign_key_check':[list(r) for r in c.execute('PRAGMA foreign_key_check')],'counts':{t:c.execute('SELECT COUNT(*) FROM '+t).fetchone()[0] for t in ['events','decisions','orders','fills','positions','cash_ledger','reservations','sig_log']},'accounts':[]}
for s in config.STRATEGIES:
 a={'strategy':s,'cash':db.cash(c,s),'ledger_sum':c.execute('SELECT COALESCE(SUM(delta),0) FROM cash_ledger WHERE strategy=?',(s,)).fetchone()[0],'equity':evaluation.equity(c,s)}
 a['all_fills']=rows(c,'SELECT f.*,o.kind,o.strategy,o.state FROM fills f JOIN orders o ON f.order_id=o.id WHERE o.strategy=?',(s,))
 a['positions']=rows(c,'SELECT * FROM positions WHERE strategy=?',(s,));ledger['accounts'].append(a)
ledger['duplicate_order_keys']=rows(c,'SELECT idem_key,COUNT(*) n FROM orders GROUP BY idem_key HAVING COUNT(*)>1');ledger['duplicate_event_decisions']=rows(c,'SELECT event_id,strategy,COUNT(*) n FROM decisions GROUP BY event_id,strategy HAVING COUNT(*)>1')
save('ledger-integrity.json',ledger)
print('exported',dest,'wallets',len(cov),'real trace',e['id'] if e else None)
c.close()
