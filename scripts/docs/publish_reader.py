from pathlib import Path
from html import escape
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import markdown

docs = Path(__file__).resolve().parents[2] / 'docs'
stem = '京东新品视觉智能体-V1开发功能文档'
sources = ('PRD.md', 'ARCHITECTURE.md', 'DATABASE.md', 'API.md', 'DECISIONS.md', 'PROGRESS.md')
page = BeautifulSoup('', 'html.parser')
for filename in sources:
    source = (docs / filename).read_text(encoding='utf-8')
    rendered = markdown.markdown(source, extensions=['tables', 'fenced_code', 'sane_lists'])
    document = BeautifulSoup(rendered, 'html.parser')
    heading = document.find('h1')
    heading.name = 'h2'
    heading['id'] = 'doc-' + Path(filename).stem.lower()
    heading.string = heading.get_text().split('｜', 1)[-1]
    page.append(document)

for anchor in page.select('p > a[id]'):
    title = anchor.parent.find_next_sibling()
    assert title.name in ('h2','h3','h4')
    title['id'] = anchor['id']
    anchor.parent.decompose()

def link(target, label):
    tag = page.new_tag('a', href='#' + target)
    tag.string = label
    return tag

sections = []
tasks = []
features = []
cases = []
rules = []
for header in page.select('h2'):
    sections.append((header['id'], header.get_text()))
page.find(id='architecture').insert_before(page.new_tag('span', id='chapter-20'))
for header in page.select('h3[id^="t-"],h3[id^="f-"],h4[id^="f-"]'):
    key = header['id']
    target = tasks if key.startswith('t-') else features
    target.append((key, header.get_text()))
    number = key[-2:]
    bar = page.new_tag('div', attrs={'class': 'destination'})
    if target is tasks:
        bar.append(link('f-' + number, '功能定义'))
        bar.append(link('api-' + number, '接口与返回值'))
        bar.append(link('tasks', '任务索引'))
    else:
        bar.append(link('t-' + number, '开发步骤 →'))
    header.insert_after(bar)

for row in page.select('tbody tr'):
    first = row.find('td')
    label = first.get_text(strip=True)
    if re.fullmatch(r'AC-\d{2}',label):
        # Progress tables can reference a case by code without defining it.
        anchor = first.find(id=label.lower())
        if anchor is None:
            continue
        row['id']=label.lower()
        anchor.decompose()
        cases.append((row['id'], label + ' ' + row.find_all('td')[1].get_text()))
    elif re.fullmatch(r'D-\d{2}',label):
        row['id']=label.lower()
        first.find(id=row['id']).decompose()
        rules.append((row['id'], label + ' ' + row.find_all('td')[1].get_text()))
    elif re.fullmatch(r'T-\d{2}',label):
        row['id']='api-' + label[-2:]
        first.clear()
        first.append(link(label.lower(),label))
    elif re.fullmatch(r'M\d',label):
        first['class']='phase'

for anchor in page.select('a[href]'):
    target = urlsplit(anchor['href'])
    filename = target.path.removeprefix('./')
    if not target.scheme and not target.netloc and filename in sources:
        anchor['href'] = '#' + (target.fragment or 'doc-' + Path(filename).stem.lower())

for node in list(page.find_all(string=re.compile(r'\b(?:AC|F|T|D)-\d\d'))):
    if node.find_parent(['a','code','pre','h1','h2','h3','h4']) or node.find_parent('td') and node.parent.find_parent('tr').find('td') is node.parent:
        continue
    bits = re.split(r'((?:AC|T|F|D)-\d\d)',str(node))
    for i, part in enumerate(bits):
        if part:
            node.insert_before(link(part.lower(),part) if i%2 else part)
    node.extract()
for table in page.select('table'):
    for head in table.select('th'):
        head['scope']='col'
    table.wrap(page.new_tag('div',attrs={'class':'table-wrap','tabindex':'0'}))
def group(title, links, opened=False):
    items=''.join(f'<a href="#{key}">{escape(label)}</a>' for key,label in links)
    flag=' open' if opened else ''
    return f'<details{flag}><summary>{title}</summary>{items}</details>'
nav = ''.join([
    group('章节目录',sections,True),group('开发任务 · T',sorted(tasks)),
    group('功能定义 · F',sorted(features)),group('验收场景 · AC',cases),group('决策与配置 · D',rules)
])
assert (len(tasks),len(features),len(cases),len(rules)) == (32,32,44,10)
html = '''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>京东新品视觉智能体 · V1 开发功能文档 2.0</title>
<style>
:root{font-family:Inter,"PingFang SC","Microsoft YaHei",sans-serif;color:#172f27;background:#fff;--green:#10573f;--line:#d9e5de;--soft:#f4f8f5;--muted:#50695f}
*{box-sizing:border-box}
body{margin:0;font-size:15px;line-height:1.86}
header{position:sticky;top:0;background:#103f33;color:#fff;z-index:4}
.top{max-width:1460px;margin:auto;min-height:60px;display:flex;align-items:center;justify-content:space-between;gap:14px;padding:10px 30px}
.top strong{font-size:16px;letter-spacing:.02em}
.top b{color:#d9f57d;margin-right:15px;font-family:system-ui}
.top div{display:flex;align-items:center;gap:20px}
header a{color:#fff;font-size:13px;text-decoration:none}
button,input{font:inherit}
button{cursor:pointer;border-radius:7px;background:#ffffff14;border:1px solid #ffffff50;color:inherit;font-size:13px;padding:4px 12px}
button:focus-visible,input:focus-visible,a:focus-visible,summary:focus-visible{outline:3px solid #81bdaa;outline-offset:3px}
.layout{display:grid;grid-template-columns:279px minmax(0,1fr);max-width:1460px;margin:auto}
aside{padding:24px 19px 40px 24px;background:var(--soft);border-right:1px solid var(--line);position:sticky;top:60px;max-height:calc(100vh - 60px);overflow:auto;overscroll-behavior:contain}
nav{font-size:13px}
nav a{display:block;padding:6px 9px;border-radius:6px;line-height:1.6;font-size:13px;color:#304a40;text-decoration:none}
nav a:hover,nav a[aria-current]{background:#daece2;color:var(--green)}
details{border-bottom:1px solid var(--line);padding-bottom:9px;margin-top:9px}
summary{font-weight:700;cursor:pointer;padding:7px}
.filter{display:flex;gap:7px;flex-direction:column;color:var(--muted);font-size:12px}
.filter input{border:1px solid #bdcfc5;background:#fff;border-radius:7px;color:inherit;padding:9px 10px;font-size:14px;width:100%}
#matches{color:var(--muted);font-size:12px;margin:6px 0}
main{max-width:1120px;min-width:0;padding:36px clamp(24px,4vw,66px) 100px;overflow-wrap:anywhere}
h1,h2,h3,h4{line-height:1.5;letter-spacing:-.02em}
h1{font-size:clamp(26px,3vw,38px);margin:6px 0 12px}
h2{margin:48px 0 16px;font-size:24px;border-top:1px solid #c8dad0;padding-top:24px}
h3,h4{font-size:18px;margin:27px 0 12px}
h3[id^="t-"]{padding:13px 18px;background:#e9f3ec;border-left:4px solid #247756;border-radius:0 8px 8px 0;color:#154735;font-size:19px;margin-top:40px}
[id]{scroll-margin-top:80px}
h2:target,h3:target,h4:target,tr:target td{background:#fff3ce}
main a{color:var(--green);text-decoration-color:#78a896;text-underline-offset:3px}
main a:hover,header a:hover{text-decoration:underline}
main a[href^="#ac-"],main a[href^="#t-"],main a[href^="#f-"]{font-variant-numeric:tabular-nums;font-weight:600}
.destination{display:flex;gap:15px;flex-wrap:wrap;margin:-2px 0 15px;font-size:13px}
p{margin:11px 0}
li{padding:3px 0}
ol,ul{padding-left:1.5em}
li::marker{color:var(--green);font-weight:600}
code{font-family:Consolas,monospace;font-size:.94em;background:#edf3ef;padding:2px 4px;border-radius:4px}
pre{background:#152f29;color:#f5fff7;border-radius:10px;padding:20px;overflow:auto;font-size:13px}
pre code{background:none;padding:0}
table{width:100%;border-collapse:collapse;font-size:13.5px;line-height:1.75;text-align:left}
.table-wrap{margin:15px 0 22px;border:1px solid var(--line);border-radius:9px;overflow:auto}
th,td{padding:11px 12px;vertical-align:top;border-bottom:1px solid var(--line)}
td:first-child{font-weight:600;min-width:90px}
th{color:#1b523d;background:#eaf2ec}
tr:nth-child(even){background:#f9fbfa}
tr:last-child td{border-bottom:0}
.intro{font-size:13px;color:var(--muted)}
.quick{display:flex;flex-wrap:wrap;gap:9px;margin-top:20px}
.quick a{background:#edf6ef;border-radius:7px;text-decoration:none;padding:7px 12px;font-size:13px}
.quick a:first-child{color:#fff;background:#135640}
#menu{display:none}
.quick+h2{margin-top:24px}
[hidden]{display:none!important}
@media(max-width:840px){
 .top{min-height:54px;gap:8px;padding:9px 14px}
 .top b,.top strong span,.top button#print{display:none}
 .top strong{font-size:14px}
 .top div{gap:11px}
 #menu{display:block;white-space:nowrap}
 .layout{display:block}
 aside{display:none;position:fixed;left:0;top:54px;bottom:0;max-height:none;width:min(360px,94vw);z-index:3;box-shadow:8px 15px 30px #1c523327}
 aside.open{display:block}
 main{padding:22px 15px 80px;font-size:14px}
 h2{font-size:21px;margin-top:30px}h3,h4{font-size:17px}
 table{min-width:575px;font-size:13px}
 .table-wrap{border-radius:5px}
 .quick a{padding:6px 9px}
 .top div a{font-size:12px}
}
@media print{
 header,aside,.quick,.destination{display:none}
 .layout{display:block}
 main{max-width:none;padding:0;font-size:10.5pt}
 .table-wrap{overflow:visible;border:0}
 table{min-width:0;font-size:9pt}
 th,td{padding:6px}
 tr,pre{break-inside:avoid}
 h2,h3,h4{break-after:avoid}
 tr:target td,h2:target,h3:target{background:transparent}
}
</style>
</head>
<body>
<header><div class="top">
<button id="menu" aria-expanded="false" aria-controls="sidebar">目录</button>
<strong><b>V1</b>京东新品<span>视觉智能体</span></strong>
<div><a href="./京东新品视觉智能体-V1开发功能思维导图.html">思维导图</a><a href="../README.md#docs">源文档</a><button id="print">打印</button></div>
</div></header>
<div class="layout">
<aside id="sidebar"><label class="filter">定位章节、任务和用例<input id="lookup" type="search" placeholder="例如 T-19、AC-42、补拍" autocomplete="off"></label>
<div id="matches" role="status"></div><nav id="nav">__NAV__</nav></aside>
<main>
<div class="intro">2026-12-23 定稿　 /　 版本 2.0</div>
<h1>V1 开发功能文档</h1>
<p class="intro">七步业务流程　·　32 个开发任务　·　44 个验收场景</p>
<div class="quick"><a href="#sequence">开工顺序</a><a href="#decisions">六项决定</a><a href="#tasks">任务索引</a><a href="#contracts">接口对照</a><a href="#acceptance">验收场景</a></div>
__CONTENT__
</main>
</div>
<script>
const sidebar=document.getElementById('sidebar');
const menu=document.getElementById('menu');
const lookup=document.getElementById('lookup');
function toggleSidebar(open){
  sidebar.classList.toggle('open',open);
  menu.setAttribute('aria-expanded',String(open));
}
menu.onclick=()=>toggleSidebar(!sidebar.classList.contains('open'));
document.getElementById('print').onclick=()=>window.print();
document.getElementById('nav').onclick=e=>{
  if(e.target.closest('a')) toggleSidebar(false);
};
document.addEventListener('keydown',e=>{if(e.key==='Escape')toggleSidebar(false)});
lookup.oninput=()=>{
  const term=lookup.value.trim().toLowerCase();
  let hits=0;
  for(const group of document.querySelectorAll('details')){
    let count=0;
    for(const item of group.querySelectorAll('a')){
      item.hidden=!item.textContent.toLowerCase().includes(term);
      if(!item.hidden)count++;
    }
    group.hidden=count===0;
    group.open=term ? count>0 : group===document.querySelector('details');
    hits+=count;
  }
  document.getElementById('matches').textContent=term?'找到 '+hits+' 个入口':'';
};
function highlight(){
  for(const item of document.querySelectorAll('nav a')){
    item.toggleAttribute('aria-current',item.hash===location.hash);
  }
  const destination=document.getElementById(location.hash.slice(1));
  if(destination?.tagName==='TR')destination.parentElement.closest('.table-wrap').scrollLeft=0;
}
addEventListener('hashchange',highlight);
highlight();
</script>
</body>
</html>'''
html = html.replace('__NAV__', nav).replace('__CONTENT__', str(page))
result=BeautifulSoup(html,'html.parser')
ids=[node['id'] for node in result.select('[id]')]
assert len(ids)==len(set(ids))
for a in result.select('a[href^="#"]'):
    assert a['href'][1:] in ids, a
(docs / (stem + '.html')).write_text(html, encoding='utf-8', newline='\n')
print('Reader',len(ids),'anchors',len(html.encode()),'bytes')
