import hashlib,json,os,time,random
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad
KEY=b'e82ckenh8dichen8'
UA='NeteaseMusic 9.0.90/5038 (iPhone; iOS 16.2; zh_CN)'
def encrypt(path,payload):
 text=json.dumps(payload,ensure_ascii=False,separators=(',',':'))
 md5=hashlib.md5(f'nobody{path}use{text}md5forencrypt'.encode()).hexdigest()
 blob=f'{path}-36cd479b6b5-{text}-36cd479b6b5-{md5}'.encode()
 return AES.new(KEY,AES.MODE_ECB).encrypt(pad(blob,16)).hex().upper()
def header(cookies,csrf=None):
 now=int(time.time())
 h={'os':'pc','appver':'3.1.17.204416','osver':'Microsoft-Windows-10-Professional-build-19045-64bit','deviceId':cookies.get('deviceId',''), 'versioncode':'140','mobilename':'','buildver':str(now),'resolution':'1920x1080','channel':'netease','requestId':f'{now*1000}_{random.randrange(10000):04d}','__csrf':csrf if csrf is not None else cookies.get('__csrf','')}
 for k in ('MUSIC_U','NMTID'):
  if cookies.get(k):h[k]=cookies[k]
 return h
async def post(client,path,payload=None):
 from http.cookies import SimpleCookie
 url=f'https://interface.music.163.com/eapi{path}'
 # Use only cookies the HTTP client selects for this host, path and time.
 # A flattened jar can contain conflicting names from unrelated paths.
 scoped=SimpleCookie(client.build_request('POST',url).headers.get('cookie',''))
 cookies={key:item.value for key,item in scoped.items()}
 body=dict(payload or {});body['header']=header(cookies);body['e_r']=False
 headers={'User-Agent':UA,'Referer':'https://music.163.com','Content-Type':'application/x-www-form-urlencoded'}
 r=await client.post(url,data={'params':encrypt('/api'+path,body)},headers=headers)
 r.raise_for_status()
 result=r.json()
 if not isinstance(result,dict): raise ValueError('invalid platform response')
 return result
