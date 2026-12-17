# 使い方: python3 tools/build.py kansya.html   （tools/items.tsv の商品カードを kansya.html の <!--GEN:枠--> 〜 <!--/GEN:枠--> に書き込む）
import sys,os,re,html
p=sys.argv[1];tsv=os.path.join(os.path.dirname(os.path.abspath(__file__)),'items.tsv')
SHOP='https://item.rakuten.co.jp/bigbossshibazaki/%s/'
rows=[];hd=None
for ln in open(tsv,encoding='utf-8'):
    ln=ln.rstrip('\n')
    if not ln or ln.startswith('#'):continue
    c=ln.split('\t')
    if hd is None: hd=c;continue
    rows.append(dict(zip(hd,c+['']*(len(hd)-len(c)))))
E=html.escape
def yen(v): return '{:,}'.format(int(v)) if v.strip() else ''
def img(r):
    if r['img']: return '<img src="img/%s" alt="%s" loading="lazy">'%(r['img'],E((r['maker']+' '+r['name']).strip()))
    return '<span class="noimg">画像<br>入力待ち</span>'
def nm(r):
    if not r['name']: return '<span class="tbd">商品名 入力待ち（%s）</span>'%E(r['id'])
    return ('<span class="mk">%s</span> '%E(r['maker']) if r['maker'] else '')+E(r['name'])
def sp(r): return E(r['spec']) if r['spec'] else '<span class="tbd">容量×ケース 入力待ち</span>'
def pr(r):
    v=yen(r['price']);return '<b>%s</b><small>円</small>'%v if v else '<span class="tbd">金額 入力待ち</span>'
P5=set(r['id'] for r in rows if r['sec'].startswith('p5'))  # ポイント5倍の商品（限界・あげちゃうにも5倍マークを付ける）
PT5='<span class="pt pu"><small>ポイント</small><b>5<small>倍</small></b></span>'
# ギフトのクーポン（価格の上に赤い札）。プレモルとエビスのギフトセット
CP_PM='https://maker-showroom.rakuten.co.jp/suntory/beer/?l-id=adsol_2530_shop_bigbossshibazaki#campaign04'
CP_EB='https://maker-showroom.rakuten.co.jp/sapporo/campaign/oseibo/?l-id=adsol_2509_shop_bigbossshibazaki'
def cpu(r):
    if r['spec']!='ギフトセット': return ''
    if 'プレミアムモルツ' in r['name']: return CP_PM
    if 'エビス' in r['name']: return CP_EB
    return ''
def cpa(r):  # カード（<a>の外）用
    u=cpu(r);return '<a class="cp-tag" href="%s" target="_blank" rel="noopener">5％OFFクーポン対象</a>'%u if u else ''
def cps(r):  # 限界（カード全体が<a>）用：JSで開く
    u=cpu(r);return '<span class="cp-tag" role="link" tabindex="0" data-href="%s">5％OFFクーポン対象</span>'%u if u else ''
BADGE={'p10':'<span class="pt pu"><small>ポイント</small><b>10<small>倍</small></b></span>','outlet':'<span class="pt ol-tag">訳アリ</span>','present':'<span class="pt">対象商品</span>'}
def card(r,sec):
    u=SHOP%r['id'];b=BADGE.get(sec,'<span class="pt pu"><small>ポイント</small><b>5<small>倍</small></b></span>' if sec.startswith('p5') else '')
    if sec=='present' and r['id'] in P5: b+=PT5
    return ('      <div class="card rkc"><a class="ph" href="%s" target="_blank" rel="noopener">%s%s</a><div class="bd"><p class="nm2">%s</p><p class="sp">%s</p>'
            '%s<p class="rk-pr">%s</p><a class="rk-buy" href="%s" target="_blank" rel="noopener">購入はコチラ</a></div></div>')%(u,b,img(r),nm(r),sp(r),cpa(r),pr(r),u)
def gk(r):
    u=SHOP%r['id']
    return ('      <a class="gk-card" href="%s" target="_blank" rel="noopener"><span class="gk-ph">%s%s</span><span class="gk-bd">'
            '<span class="gk-nm">%s</span><span class="gk-sp">%s</span>%s<span class="gk-now"><i>感謝デー価格</i>%s<em>（税込）</em></span><span class="gk-btn">購入はコチラ</span></span></a>')%(u,(PT5.replace('pt pu','pt5') if r['id'] in P5 else ''),img(r),nm(r),sp(r),cps(r),pr(r))
h=open(p,encoding='utf-8').read()
for sec in sorted(set(r['sec'] for r in rows)):
    body='\n'.join(gk(r) if sec=='genkai' else card(r,sec) for r in rows if r['sec']==sec)
    h,n=re.subn(r'(<!--GEN:%s-->).*?(<!--/GEN:%s-->)'%(sec,sec),lambda m:m.group(1)+'\n'+body+'\n      '+m.group(2),h,flags=re.S)
    print(sec,n,'枠' if n else '★ページに枠がない')
open(p,'w',encoding='utf-8').write(h)
left=sum(1 for r in rows if not(r['name'] and r['spec'] and r['price']))
print('入力待ちの商品:',left,'/',len(rows))
