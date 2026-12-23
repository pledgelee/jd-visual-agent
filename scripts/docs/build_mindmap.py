from pathlib import Path
import json
import re


root = Path(__file__).resolve().parents[2]
document = root / 'docs/京东新品视觉智能体-V1开发功能文档.md'
text = document.read_text(encoding='utf-8')
text = re.sub(r'^<a id="[^"]+"></a>\n+', '', text, flags=re.M)
matches = list(re.finditer(r'^#{3,4} (F-\d{2}) (.+)$', text, re.M))
features = {}
for index, match in enumerate(matches):
    next_heading = re.search(r'^#{1,4} ', text[match.end():], re.M)
    end = match.end() + next_heading.start() if next_heading else len(text)
    content = text[match.end():end].strip()
    paragraphs = []
    for paragraph in content.split('\n\n'):
        if paragraph.startswith('|'):
            lines = [line for line in paragraph.splitlines() if line.startswith('|') and not re.match(r'^\|[- :|]+$', line)]
            paragraphs.extend(' · '.join(part.strip().strip('`') for part in line.strip('|').split('|')) for line in lines)
        else:
            paragraphs.append(re.sub(r'[*`]', '', paragraph))
    features[match.group(1)] = {'id': match.group(1), 'title': match.group(2), 'paragraphs': paragraphs}

task_matches = list(re.finditer(r'^### (T-\d{2}) (.+)$', text, re.M))
for match in task_matches:
    next_heading = re.search(r'^#{1,3} ', text[match.end():], re.M)
    end = match.end() + next_heading.start() if next_heading else len(text)
    task_id = match.group(1)
    feature = features['F-' + task_id[2:]]
    feature['paragraphs'].append('开发步骤 · ' + task_id + ' ' + match.group(2))
    feature['paragraphs'].extend(re.sub(r'[*`]', '', paragraph) for paragraph in text[match.end():end].strip().split('\n\n'))
assert len(task_matches) == len(features)
for key,feature in features.items():
    assert not any('<a id=' in p for p in feature['paragraphs'])
    assert any('开发步骤 · T-' in p for p in feature['paragraphs'])
    assert any('AC-' in p for p in feature['paragraphs'])
    feature['task'] = key.replace('F-','T-')
    feature['phase'] = re.search(r'^\| (M\d) \| \['+feature['task']+r' ',text,re.M)[1]


topics = [
    {'id': 'topic1', 'name': '项目与生图全流程', 'hint': '项目入口、任务、版本与模型扩展', 'color': '#276453', 'features': ['F-01', 'F-16', 'F-22', 'F-23', 'F-24', 'F-25', 'F-31']},
    {'id': 'topic2', 'name': '商品资料与补拍', 'hint': '资料维护、文件版本、补拍与证据', 'color': '#80612b', 'features': ['F-04', 'F-05', 'F-06', 'F-07', 'F-08', 'F-09']},
    {'id': 'topic3', 'name': '商品事实确认', 'hint': '来源核对、冲突裁决、事实文案确认', 'color': '#7a4d63', 'features': ['F-10', 'F-11']},
    {'id': 'topic4', 'name': '创意样稿与批量制作', 'hint': '方向、模型、分镜与费用授权', 'color': '#365b91', 'features': ['F-12', 'F-13', 'F-14', 'F-15']},
    {'id': 'topic5', 'name': '质量审核与素材交付', 'hint': '分类验收、修改追加、正式包和交接', 'color': '#7e5a25', 'features': ['F-17', 'F-18', 'F-19', 'F-20', 'F-21', 'F-32']},
    {'id': 'topic6', 'name': '账号、权限、日志与账单', 'hint': '成员、登录、审计、费用与设置', 'color': '#3d6471', 'features': ['F-02', 'F-03', 'F-26', 'F-27', 'F-28', 'F-29', 'F-30']},
]
assigned = [feature for topic in topics for feature in topic['features']]
assert len(features) == 32 and set(assigned) == set(features) and len(assigned) == 32

template = '''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>V1 开发功能思维导图｜京东新品视觉智能体</title>
<style>
:root{font-family:Inter,"Microsoft YaHei","PingFang SC",system-ui,sans-serif;color:#18352a;background:#f3f6f2;--line:#d7e3d8;--green:#164f3c;--muted:#586e62}
*{box-sizing:border-box}body{margin:0;font-size:14px;line-height:1.65}button,input,a{font:inherit}button{cursor:pointer;color:inherit}button:focus-visible,a:focus-visible,input:focus-visible{outline:3px solid #6f9bd0;outline-offset:3px}[hidden]{display:none!important}a{color:var(--green);text-underline-offset:4px}
header{background:#fff;border-bottom:1px solid var(--line)}.header-inner{max-width:1550px;margin:auto;padding:23px 28px;display:flex;justify-content:space-between;gap:24px;align-items:center}.eyebrow{color:#557967;font-size:11px;letter-spacing:.12em;margin:0 0 5px}h1{font-size:25px;line-height:1.4;margin:0;letter-spacing:-.04em}.header-inner>p{font-size:12px;max-width:340px;color:var(--muted);margin:0}.header-inner>p b{color:#244f3c}
main{max-width:1550px;margin:auto;padding:23px 28px 35px}.toolbar{display:flex;flex-wrap:wrap;justify-content:space-between;gap:13px;margin-bottom:18px}.search{display:flex;gap:9px;align-items:center;white-space:nowrap;flex:1;max-width:500px;font-size:12px;color:var(--muted)}input{padding:10px 13px;border:1px solid #bacebd;border-radius:9px;min-width:120px;width:100%;background:white;color:#18352a}.controls{display:flex;gap:7px;align-items:center;flex-wrap:wrap}.controls button{border:1px solid var(--line);border-radius:8px;background:#fff;font-size:12px;padding:8px 12px}.controls button[aria-pressed=true]{border-color:var(--green);background:#e7f1e8;font-weight:700}.status{color:var(--muted);font-size:12px;margin:8px 0 15px}.flow{display:flex;gap:7px;flex-wrap:wrap;margin:0 0 22px}.flow span{padding:5px 10px;border:1px solid var(--line);background:#fff;border-radius:7px;font-size:12px}.flow span:not(:last-child):after{content:" →";color:#7e9788;margin-left:5px}
.workspace{display:grid;grid-template-columns:minmax(0,1fr) 360px;gap:18px;align-items:start}.map-viewport{overflow:auto;max-height:1080px;background:#fbfdf9;border:1px solid var(--line);border-radius:15px;overscroll-behavior:contain}.map-sizer{position:relative}.canvas{position:relative;width:1420px;height:1080px;transform-origin:0 0}.edges{position:absolute;inset:0;width:100%;height:100%;pointer-events:none}.edges path{fill:none;stroke:#b4ccba;stroke-width:2}.root{position:absolute;left:590px;top:451px;width:240px;background:#164f3c;color:white;border-radius:17px;padding:23px;text-align:center;box-shadow:0 10px 30px #173c2420}.root strong{display:block;font-size:21px;line-height:1.5}.root small{display:block;color:#cee6d3;margin-top:8px;font-size:12px}.branch{position:absolute;width:440px;background:#fff;border:1px solid var(--line);border-radius:13px;box-shadow:0 6px 18px #183c2507;padding:15px}.branch.left{left:30px}.branch.right{left:950px}.branch.row0{top:25px}.branch.row1{top:380px}.branch.row2{top:735px}.branch-header{display:flex;justify-content:space-between;gap:10px;align-items:center;background:transparent;border:0;padding:0;width:100%;text-align:left}.branch-header strong{font-size:17px;color:var(--branch-color)}.branch-header small{display:block;color:var(--muted);font-weight:400;font-size:11px;margin-top:3px}.branch-header .chevron{font-size:20px;color:var(--muted);width:22px;text-align:center}.leaves{list-style:none;padding:9px 0 0 12px;margin:10px 0 0;border-left:2px solid var(--line)}.leaf{position:relative;margin:0}.leaf:before{content:"";position:absolute;left:-12px;top:18px;width:9px;border-top:1px solid var(--line)}.leaf button{display:flex;width:100%;gap:10px;align-items:baseline;text-align:left;background:#fff;border:1px solid transparent;border-radius:7px;padding:5px 8px;font-size:16px;line-height:1.35}.leaf button:hover{background:#edf4ed}.leaf button[aria-pressed=true]{border-color:#9dbba7;background:#edf6ed}.leaf code{font-size:12px;color:var(--muted);white-space:nowrap}.leaf .name{flex:1}.match-count{display:block;border-radius:6px;background:#f0f5ee;padding:2px 7px;color:var(--branch-color);font-size:11px}.branch.collapsed .leaves{display:none}.branch.collapsed .chevron{transform:rotate(-90deg)}
.detail{position:sticky;top:18px;background:white;border:1px solid var(--line);border-radius:14px;padding:22px;max-height:1000px;overflow:auto}.detail-label{font-size:11px;color:var(--muted);margin:0 0 9px}.detail h2{font-size:20px;margin:0 0 13px;line-height:1.5}.detail-body p{white-space:pre-line;font-size:12px;line-height:1.9;color:#3d5948;margin:12px 0}.detail-note{font-size:11px;color:#7d572b;background:#fff7e7;border:1px solid #e9d7b7;border-radius:8px;padding:11px;margin:18px 0}.detail a{font-size:12px}.empty{font-size:14px;padding:45px;text-align:center;color:var(--muted)}.footer{font-size:12px;color:var(--muted);margin:22px 0 0}.footer a{margin-right:16px}.view-list .map-viewport{max-height:none}.view-list .map-sizer{width:auto!important;height:auto!important}.view-list .canvas{width:auto;height:auto;transform:none!important;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:15px;padding:16px}.view-list .edges,.view-list .root{display:none}.view-list .branch{position:static;width:auto}
@media(max-width:1200px){.workspace{grid-template-columns:minmax(0,1fr) 315px}.detail{padding:18px}.header-inner>p{max-width:280px}.view-list .canvas{grid-template-columns:1fr}}
@media(max-width:800px){.header-inner{padding:19px 16px;display:block}.header-inner>p{max-width:none;margin-top:10px}.header-inner h1{font-size:22px}main{padding:18px 15px}.workspace{grid-template-columns:1fr}.detail{position:static;max-height:none}.toolbar{display:block}.search{max-width:none}.controls{margin-top:12px}.map-viewport{max-height:680px}.flow{gap:5px}.flow span{font-size:11px;padding:4px 7px}.view-list .canvas{padding:11px}.branch-header strong{font-size:15px}.leaf button{font-size:12px;padding:7px 5px}}
@media print{header{border:0}.toolbar,.status,.flow,.detail,.footer{display:none}.workspace{display:block}.map-viewport{max-height:none;overflow:visible;border:0}.map-sizer{width:auto!important;height:auto!important}.canvas{width:auto;height:auto;display:grid;grid-template-columns:1fr 1fr;gap:15px;transform:none!important}.edges,.root{display:none}.branch{position:static;width:auto;break-inside:avoid}.leaves{display:block!important}main{padding:0}}
#detailActions{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:10px 0 14px}
#detailActions button{padding:6px 10px;border:1px solid var(--line);background:#fff;border-radius:7px;font-size:13px}
#detailActions button[aria-pressed=true]{background:var(--green);color:#fff}
.detail-body p{font-size:13px;line-height:1.8;overflow-wrap:anywhere}
.detail-body .single-step{padding-bottom:9px;border-bottom:1px solid var(--line)}
.detail-body h3{font-size:15px;margin:14px 0;color:var(--green)}
.detail{max-height:calc(100vh - 36px)}
.leaf button{padding-block:4px}
.branch-header:focus-visible{outline-offset:4px}
.view-list .leaf button{font-size:14px;padding:7px 8px}
@media(max-width:800px){.detail{max-height:none}.view-list .leaf button{font-size:13px}.header-inner{padding-bottom:12px}.detail-body p{font-size:14px}}
</style>
</head>
<body>
<header><div class="header-inner"><div><p class="eyebrow">2026-12-23 · 开发规范 2.0</p><h1>京东新品视觉智能体 · 功能思维导图</h1></div><p><b>32 项功能 · 32 个开发任务 · 7 步流程</b><br>从功能查看开发步骤、关键接口和 44 个验收场景。</p></div></header>
<main>
<div class="toolbar"><label class="search" for="search">查找功能<input id="search" type="search" placeholder="搜索功能、T-19、AC-42 或步骤内容" autocomplete="off"></label><div class="controls"><button id="mapView" aria-pressed="true">思维导图</button><button id="listView" aria-pressed="false">列表</button><button id="expandAll">全部展开</button><button id="collapseAll">收起分支</button><button id="zoomOut" aria-label="缩小">−</button><span id="zoomLabel" class="detail-label">70%</span><button id="zoomIn" aria-label="放大">＋</button></div></div>
<p class="status" id="status" aria-live="polite"></p>
<div class="flow" aria-label="项目七步流程"><span>1 资料输入</span><span>2 补拍指导</span><span>3 商品事实</span><span>4 创意样稿</span><span>5 批量制作</span><span>6 质量审核</span><span>7 素材交付</span></div>
<div class="workspace" id="workspace"><section class="map-viewport" id="viewport" aria-label="六专题功能思维导图"><div class="map-sizer" id="sizer"><div class="canvas" id="canvas"><svg class="edges" id="edges" aria-hidden="true" viewBox="0 0 1420 1080"></svg><div class="root"><strong>京东新品<br>视觉智能体 V1</strong><small>商品资料 → 正式素材包<br>项目与平台功能贯通</small></div></div></div><div id="empty" class="empty" hidden>没有匹配的功能，请尝试“账单”“补拍”或功能编号。</div></section>
<aside class="detail" aria-labelledby="detailTitle"><p class="detail-label" id="detailLabel">功能详情</p><h2 id="detailTitle">点击功能查看详情</h2><div id="detailActions" hidden>
<button id="featureView" aria-pressed="true">功能定义</button><button id="taskView" aria-pressed="false">开发步骤</button>
<a id="apiLink" href="./京东新品视觉智能体-V1开发功能文档.html#contracts">接口</a>
</div><div class="detail-body" id="detailBody"><p>左侧六个分支覆盖本轮全部功能。点击任意功能，可查看操作、开发步骤与验收条件。</p></div><p class="detail-note">第 16 节记录负责人决定。开发顺序从服务器运行基础与事件记录开始，详见第 19 节。</p><a href="./京东新品视觉智能体-V1开发功能文档.html" id="documentLink">打开完整开发功能文档 →</a></aside></div>
<p class="footer"><a href="./京东新品视觉智能体-V1开发功能文档.html">开发功能文档</a><a href="./京东新品视觉智能体-V1产品原型.html">七步产品原型</a>本页可离线打开，搜索覆盖详细功能内容。</p>
</main>
<script>
const features=__FEATURES__;
const topics=__TOPICS__;
const canvas=document.getElementById('canvas');
const workspace=document.getElementById('workspace');
const status=document.getElementById('status');
const edges=document.getElementById('edges');
let scale=0.7;
let selected='';
let mode='map';
const collapsed=new Set();
const docPath='./京东新品视觉智能体-V1开发功能文档.html';
let readingTask=false;
function selectFeature(id,task=readingTask,scroll=true){
 const feature=features[id];
 if(!feature)return;
 selected=id;
 readingTask=task;
 const topic=topics.find(topic=>topic.features.includes(id));
 document.getElementById('detailLabel').textContent=topic.name+' · '+feature.phase+' · '+id+' / '+feature.task;
 document.getElementById('detailTitle').textContent=feature.title;
 document.getElementById('detailActions').hidden=false;
 document.getElementById('featureView').setAttribute('aria-pressed',String(!task));
 document.getElementById('taskView').setAttribute('aria-pressed',String(task));
 document.getElementById('apiLink').href=docPath+'#api-'+id.slice(2);
 document.getElementById('documentLink').href=docPath+'#'+(task?feature.task:id).toLowerCase();
 document.getElementById('documentLink').textContent='打开文档中的 '+(task?feature.task:id)+' →';
 const body=document.getElementById('detailBody');
 body.replaceChildren();
 const divider=feature.paragraphs.findIndex(text=>text.startsWith('开发步骤 · T-'));
 const entries=task?feature.paragraphs.slice(divider):feature.paragraphs.slice(0,divider);
 entries.forEach(text=>{
   if(text.startsWith('开发步骤 · ')){
     const title=document.createElement('h3');
     title.textContent=text.slice('开发步骤 · '.length);
     body.appendChild(title);
     return;
   }
   for(const line of text.split(String.fromCharCode(10))){
     if(!line.trim())continue;
     const paragraph=document.createElement('p');
     if(task&&/^[0-9]+[.]/.test(line))paragraph.className='single-step';
     for(const part of line.split(/(AC-[0-9]{2})/)){
       if(/^AC-[0-9]{2}$/.test(part)){
         const link=document.createElement('a');
         link.textContent=part;link.href=docPath+'#'+part.toLowerCase();paragraph.append(link);
       }else{paragraph.append(part)}
     }
     body.appendChild(paragraph);
   }
 });
 document.querySelector('.detail').scrollTop=0;
 document.querySelectorAll('[data-feature]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.feature===id)));
 history.replaceState({},'',location.pathname+location.search+'#'+(task?feature.task:id));
 if(scroll&&innerWidth<=800)document.querySelector('.detail').scrollIntoView({block:'start'});
}
document.getElementById('featureView').onclick=()=>selectFeature(selected,false);
document.getElementById('taskView').onclick=()=>selectFeature(selected,true);
function updateZoom(){
 document.getElementById('sizer').style.width=1420*scale+'px';
 document.getElementById('sizer').style.height=1080*scale+'px';
 canvas.style.transform='scale('+scale+')';
 document.getElementById('zoomLabel').textContent=Math.round(scale*100)+'%';
 document.getElementById('zoomIn').disabled=mode==='list'||scale>=1.2;
 document.getElementById('zoomOut').disabled=mode==='list'||scale<=0.4;
}
function draw(){
 document.querySelectorAll('.branch').forEach(branch=>branch.remove());edges.replaceChildren();
 const query=document.getElementById('search').value.trim().toLowerCase();
 let count=0,branchCount=0;
 topics.forEach((topic,index)=>{
  const topicMatch=topic.name.toLowerCase().includes(query);
  const byCode=/^[ft]-[0-9]{2}$/.test(query);
  const matching=topic.features.filter(id=>byCode ? id.slice(2)===query.slice(2) : !query||topicMatch||(id+' '+features[id].title+' '+features[id].paragraphs.join(' ')).toLowerCase().includes(query));
  if(!matching.length)return;count+=matching.length;branchCount++;
  const left=index<3,row=index%3;
  const branch=document.createElement('section');branch.className='branch '+(left?'left':'right')+' row'+row;
  const isCollapsed=collapsed.has(topic.id);branch.classList.toggle('collapsed',isCollapsed);branch.style.setProperty('--branch-color',topic.color);branch.dataset.topic=topic.id;
  const heading=document.createElement('button');heading.className='branch-header';heading.setAttribute('aria-expanded',String(!isCollapsed));
  const text=document.createElement('span'),title=document.createElement('strong'),hint=document.createElement('small');title.textContent=topic.name;hint.textContent=topic.hint;text.append(title,hint);
  const toggle=document.createElement('span');toggle.className='chevron';toggle.textContent='⌄';heading.append(text,toggle);heading.onclick=()=>{if(collapsed.has(topic.id))collapsed.delete(topic.id);else collapsed.add(topic.id);draw()};
  const leaves=document.createElement('ul');leaves.className='leaves';
  matching.forEach(id=>{const leaf=document.createElement('li');leaf.className='leaf';const button=document.createElement('button');button.dataset.feature=id;button.setAttribute('aria-pressed',String(selected===id));const code=document.createElement('code');code.textContent=id;const name=document.createElement('span');name.className='name';name.textContent=features[id].title;button.append(code,name);button.onclick=()=>selectFeature(id,query.startsWith("t-")||query.startsWith("ac-")||(!query&&readingTask));leaf.appendChild(button);leaves.appendChild(leaf)});
  branch.append(heading,leaves);canvas.appendChild(branch);
  const edge=document.createElementNS('http://www.w3.org/2000/svg','path');const sourceX=left?590:830,targetX=left?470:950,targetY=row*355+25+(isCollapsed?42:Math.min(155,60+matching.length*17));edge.setAttribute('d','M '+sourceX+' 520 C '+(left?520:900)+' 520 '+(left?540:880)+' '+targetY+' '+targetX+' '+targetY);edges.appendChild(edge);
 });
 document.getElementById('empty').hidden=count>0;document.getElementById('sizer').hidden=count===0;
 status.textContent=query?'找到 '+count+' 项功能，分布于 '+branchCount+' 个专题':'共 32 项功能，点击分支可展开收起，点击功能查看操作与约束。';
 updateZoom();
}
document.getElementById('search').oninput=()=>{
 collapsed.clear();
 if(document.getElementById('search').value.trim())setView('list');
 else draw();
};
document.getElementById('expandAll').onclick=()=>{collapsed.clear();draw()};
document.getElementById('collapseAll').onclick=()=>{topics.forEach(topic=>collapsed.add(topic.id));draw()};
document.getElementById('zoomIn').onclick=()=>{scale=Math.min(1.2,Math.round((scale+.1)*10)/10);updateZoom()};
document.getElementById('zoomOut').onclick=()=>{scale=Math.max(.4,Math.round((scale-.1)*10)/10);updateZoom()};
function setView(value){mode=value;workspace.classList.toggle('view-list',value==='list');document.getElementById('mapView').setAttribute('aria-pressed',String(value==='map'));document.getElementById('listView').setAttribute('aria-pressed',String(value==='list'));draw()}
document.getElementById('mapView').onclick=()=>setView('map');document.getElementById('listView').onclick=()=>setView('list');
if(innerWidth<800)setView('list');else draw();
const initial=location.hash.slice(1).toUpperCase();
const initialId=initial.replace(/^T-/,'F-');
if(Object.hasOwn(features,initialId))selectFeature(initialId,initial.startsWith('T-'));
</script>
</body>
</html>'''

result = template.replace('__FEATURES__', json.dumps(features, ensure_ascii=False)).replace('__TOPICS__', json.dumps(topics, ensure_ascii=False))
target = root / 'docs/京东新品视觉智能体-V1开发功能思维导图.html'
target.write_text(result, encoding='utf-8', newline='\n')
print('Built', target.name, len(features), 'features', len(result.encode()), 'bytes')
