"""Independent post-run readback from XLSX. No dependency on the agents or their parser."""
import json,sys,time,re,html
from pathlib import Path
from datetime import datetime
from urllib.parse import urlparse, parse_qs
import requests
from bs4 import BeautifulSoup
from xlsx_check import iter_links as sheet

def audit(url):
    u=urlparse(url)
    if u.hostname not in ('www.bilibili.com','www.youtube.com') or u.scheme!='https' or u.port or u.username:
        return {"review":"请人工回看该平台"}
    resp=requests.get(url,timeout=18,allow_redirects=False,headers={'User-Agent':'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36'})
    raw=resp.content.decode('utf8',errors='replace')
    if resp.status_code!=200:return {"http":resp.status_code}
    soup=BeautifulSoup(raw,'html.parser')
    def meta(selector):
        m=soup.select_one(selector)
        return m.get('content','') if m else ''
    title=meta('meta[property="og:title"]')
    if u.hostname=="www.youtube.com":
        vid=parse_qs(u.query)['v'][0]
        canonical=meta('meta[property="og:url"]')
        duration=meta('meta[itemprop="duration"]')
        if not duration:return {"http":200,"review":"无页面时长或要求登录"}
        seconds=sum(int(t)*{"H":3600,"M":60,"S":1}[k] for t,k in re.findall(r"(\d+)([HMS])",duration))
        identified=meta('meta[itemprop="videoId"]')==vid or parse_qs(urlparse(canonical).query).get("v")==[vid]
        method='Open Graph、视频 ID、ISO 8601 时长'
    else:
        vid=u.path.split('/')[2]
        state=json.JSONDecoder().raw_decode(raw.split('__INITIAL_STATE__=',1)[1])[0]
        data=state['videoData']
        identified=vid in [data['bvid'],'av'+str(data['aid'])]
        pg=int(parse_qs(u.query).get('p',['1'])[0])
        seconds=int(data['pages'][pg-1]['duration'])
        title=title or soup.title.get_text()
        method='详情页标题、视频 ID、对应分 P 秒数'
    return dict(http=200,identified=identified,title=title,seconds=seconds,method=method)

def norm(x):return re.sub(r"[\W_]","",html.unescape(x).casefold())

if __name__=='__main__':
    folder=Path(sys.argv[1])
    results=[]
    for url,title,seconds in sheet(folder):
        try: obs=audit(url)
        except Exception as e:obs=dict(review=type(e).__name__)
        ok=bool(obs.get("identified") and abs(obs.get("seconds",-10)-seconds)<=2 and
                norm(title.split(" / ")[0]) in norm(obs.get("title","")))
        results.append(dict(url=url,verified=ok,observed=obs,expected_seconds=seconds))
        print(ok,obs,flush=True)
        time.sleep(1.5)
    out=dict(time=datetime.now().astimezone().isoformat(timespec="seconds"),count=len(results),
            passed=sum(x['verified'] for x in results),records=results)
    outfile=folder/('复查-'+datetime.now().strftime('%H%M%S')+'.json')
    outfile.write_text(json.dumps(out,ensure_ascii=False,indent=2))
    print(outfile)
    sys.exit(0 if out['count']==out['passed'] else 1)
