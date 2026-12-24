const elements = Object.fromEntries([...document.querySelectorAll('[id]')].map(element => [element.id, element]));
const statusNames = {queued: '排队中', running: '生成中', waiting: '等待上游', succeeded: '已完成', failed: '失败', uncertain: '待核对', save_failed: '保存待恢复', cancelled: '已取消'};
let catalog = {providers: [], models: []};
let sessionToken;
let sessionPermissions;
let localWorkbench = false;
let selection;
let referenceAsset;
let submitting = false;
let uploading = false;
let granting = false;
let lastJobs = '';
let jobsRequest;
const retryStorage = 'jd-generation-retries';
const passivePoll = {headers: {'X-JD-Workbench-Poll': '1'}};
let retryKeys = new Map();
let formFingerprint;
let legacyRetry;
try {
  retryKeys = new Map(JSON.parse(sessionStorage.getItem(retryStorage)) || []);
  legacyRetry = JSON.parse(sessionStorage.getItem('jd-generation-request'));
} catch {}

const denialMessages = {
  login_required: '请先登录。',
  owner_required: '仅店铺负责人可执行此操作。',
  project_required: '请先选择项目。',
  project_membership_required: '当前账号无权访问此项目。',
  role_not_allowed: '当前账号无权执行此操作。',
};
const authorizationStatuses = {approved: '可用', revoked: '已撤回', expired: '已到期', exhausted: '额度已用完', invalid: '范围无效'};

function notify(message, error = false) {
  elements.notice.textContent = message;
  elements.notice.className = error ? 'notice error' : 'notice';
  elements.notice.hidden = false;
}

async function api(path, options = {}) {
  const response = await fetch(path, {...options, headers: {'X-JD-Session': sessionToken || '', ...options.headers}});
  if (!response.ok) {
    if (response.status === 401) window.location.replace('/app#/login');
    let message = '请求失败，请稍后重试';
    try {
      const body = await response.json();
      message = typeof body.detail === 'string' ? body.detail : '请求参数未通过检查';
    } catch {}
    throw Object.assign(new Error(message), {status: response.status});
  }
  return response.json();
}

function options(select, values, preferred) {
  select.replaceChildren(...values.map(value => new Option(value.label ?? value, value.value ?? value)));
  if ([...select.options].some(option => option.value === preferred)) select.value = preferred;
}

function currentModel() {
  return catalog.models.find(model => model.provider_id === elements.provider.value && model.id === elements.model.value);
}

function allows(resource, action) {
  return resource?.allowed_actions?.includes(action) === true;
}

function denial(resource, action, fallback) {
  const reason = resource?.denial_reasons?.[action] || resource?.denial_reasons?.['*'];
  return denialMessages[reason] || reason || fallback;
}

function currentProvider() {
  return catalog.providers.find(provider => provider.id === elements.provider.value);
}

function requiresAuthorization() {
  return !localWorkbench && currentProvider()?.simulation_only !== true;
}

function projectAllows(action) {
  return localWorkbench || allows(selection?.project, action);
}

function projectDenial(action, fallback) {
  return selection ? denial(selection.project, action, fallback) : '请先选择项目。';
}

function projectPath(context) {
  return '/api/projects/' + encodeURIComponent(context.project.id);
}

function generationScope() {
  const operation = elements.operation.value;
  return {
    provider_id: elements.provider.value, model: elements.model.value, modality: elements.modality.value,
    operation, size: elements.size.value, quality: elements.quality.value, count: Number(elements.count.value),
    ...(elements.modality.value === 'video'
      ? {duration: Number(elements.duration.value), frame_rate: Number(elements.frameRate.value)} : {}),
    reference_asset_id: operation === 'edit' ? referenceAsset?.id || null : null,
  };
}

function grantStatus(grant) {
  if (grant.status !== 'approved') return grant.status;
  if (!(Date.parse(grant.expires_at) > Date.now())) return 'expired';
  if (grant.used_calls >= grant.max_calls || grant.used_images >= grant.max_images) return 'exhausted';
  return 'approved';
}

function grantDenial(grant, scope) {
  if (!grant) return '请选择一份有效的负责人授权。';
  const status = grantStatus(grant);
  if (status !== 'approved') return '此授权' + (authorizationStatuses[status] || '不可用') + '。';
  const fields = ['provider_id', 'model', 'modality', 'operation', 'size', 'quality'];
  if (fields.some(field => grant[field] !== scope[field]) ||
      grant.scope.duration !== scope.duration || grant.scope.frame_rate !== scope.frame_rate ||
      (grant.scope.count !== undefined && grant.scope.count !== scope.count) ||
      (grant.scope.reference_asset_id || null) !== scope.reference_asset_id) {
    return '当前生成设置超出所选授权的批准范围。';
  }
  if (scope.count > grant.max_images - grant.used_images) return '所选授权的剩余图片额度不足。';
  return '';
}

function selectedGrant(context = selection, id = elements.authorization.value) {
  return context?.authorizations.find(grant => grant.id === id);
}

function describeScope(scope) {
  return [
    ['服务商', scope.provider_id], ['模型', scope.model], ['媒体类型', scope.modality === 'image' ? '图片' : '视频'],
    ...(scope.modality === 'video' ? [['时长（秒）', scope.duration], ['帧率', scope.frame_rate]] : []),
    ['操作', scope.operation === 'edit' ? '参考图编辑' : '文字生图'], ['尺寸', scope.size], ['质量', scope.quality],
  ];
}

function describeReference(scope) {
  return scope.operation === 'edit' ? [['参考图', scope.reference_asset_id || '请先选择参考图']] : [];
}

function renderDetails(list, details) {
  list.replaceChildren(...details.flatMap(([label, value]) => {
    const term = document.createElement('dt');
    const description = document.createElement('dd');
    term.textContent = label;
    description.textContent = value;
    return [term, description];
  }));
}

function renderAuthorization(scope) {
  const formal = requiresAuthorization();
  const project = selection?.project;
  const canGrant = allows(project, 'approval.budget');
  const canList = allows(project, 'authorization.read');
  const grant = selectedGrant();
  elements.authorizationSection.hidden = !formal || !currentModel() || !project;
  elements.authorizationSelection.hidden = !canList || Boolean(selection?.authorizationError);
  elements.authorizationManageHint.hidden = !canList || canGrant;
  elements.authorizationManageHint.textContent = elements.authorizationManageHint.hidden ? '' :
    '创建或撤回授权时，' + denial(project, 'approval.budget', '当前账号无权执行此操作。');
  elements.grantDetails.hidden = !canGrant;
  elements.createAuthorization.disabled = !canGrant || !currentModel() || termsBlocked() || granting || uploading ||
    submitting || (scope.operation === 'edit' && !scope.reference_asset_id);
  elements.authorizationSummary.hidden = !grant;
  if (grant) {
    renderDetails(elements.authorizationSummary, [
      ...describeScope({...grant, ...grant.scope}), ...describeReference({...grant, ...grant.scope}),
      ['单次张数', grant.status === 'invalid' ? '不可用' : grant.scope.count ?? '按剩余额度'],
      ['调用上限', grant.max_calls], ['已调用', grant.used_calls],
      ['图片上限', grant.max_images], ['已用张数', grant.used_images],
      ['到期时间', new Date(grant.expires_at).toLocaleString('zh-CN', {timeZoneName: 'short'})],
      ['状态', authorizationStatuses[grantStatus(grant)] || '不可用'], ['授权编号', grant.id],
    ]);
  }
  if (canGrant) renderDetails(elements.grantScope, [
    ...describeScope(scope), ...describeReference(scope), ['单次张数', scope.count],
  ]);
  if (!formal || !selection) return '';
  let message;
  if (!canList) message = denial(project, 'authorization.read', '当前账号无法读取负责人授权。');
  else if (selection.authorizationError) message = selection.authorizationError;
  else if (!selection.authorizationsReady) message = '正在加载项目授权。';
  else if (!selection.authorizations.length) message = '此项目尚无服务调用授权。';
  else message = grantDenial(grant, scope);
  elements.authorizationHint.textContent = message;
  return message;
}

function updateControls() {
  const model = currentModel();
  const scope = generationScope();
  const authorizationDenial = renderAuthorization(scope);
  const replay = retryKeys.has(requestFingerprint(jobPayload(scope)).value);
  const uploadAllowed = projectAllows('asset.upload');
  elements.referenceArea.hidden = scope.operation !== 'edit';
  elements.referenceFile.disabled = !uploadAllowed || uploading || submitting;
  elements.referenceHint.textContent = uploadAllowed
    ? 'PNG、JPEG、WebP，最大 30 MB。提交编辑时，参考图会发送给选定服务商。'
    : projectDenial('asset.upload', '当前项目不允许上传参考图。');
  let message = '';
  if (!projectAllows('job.create')) message = projectDenial('job.create', '当前项目不允许提交任务。');
  else if (!model) message = '请选择可用的服务商和模型。';
  else if (!replay && termsBlocked()) message = '服务条款未核验或已过期，请联系负责人。';
  else if (!scope.count) message = '请选择可用的参数组合。';
  else if (scope.operation === 'edit' && !scope.reference_asset_id) message = '请先上传或选择一张参考图。';
  else if (!replay) message = authorizationDenial;
  elements.submit.disabled = Boolean(message) || submitting || uploading || granting;
  elements.newTask.disabled = submitting || uploading;
  elements.billing.hidden = !model || (!localWorkbench && !requiresAuthorization());
  elements.billing.textContent = localWorkbench
    ? '提交会调用所选模型并产生供应商费用。实际费用以供应商使用记录为准。'
    : '正式提交会调用所选模型并产生供应商费用。实际费用以供应商使用记录为准。';
  elements.submitHint.textContent = message || (authorizationDenial && replay
    ? '可再次提交同一请求编号以查找原任务。新请求需要可用授权。'
    : '重复提交同一份请求会返回原任务，另一次生成可点击“新建任务”。');
}

function termsBlocked() {
  return requiresAuthorization() && currentModel()?.terms_status !== 'verified';
}

function updateParameters() {
  const model = currentModel();
  const video = model?.modality === 'video';
  elements.videoOptions.hidden = !video;
  options(elements.duration, model?.durations.map(String) || [], elements.duration.value);
  options(elements.frameRate, model?.frame_rates.map(String) || [], elements.frameRate.value);
  let rows = model?.combinations || [];
  const labels = {edit: '参考图编辑', generate: video ? '文字生成视频' : '文字生图'};
  for (const key of ['operation', 'size', 'quality']) {
    const choices = [...new Set(rows.map(row => row[key]))];
    const select = elements[key];
    options(select, choices.map(value => ({value, label: key === 'operation' ? labels[value] : value})), select.value);
    rows = rows.filter(row => row[key] === select.value);
  }
  const max = rows[0]?.max_count || 0;
  options(elements.count, Array.from({length: max}, (_, i) =>
    ({value: String(i + 1), label: (i + 1) + (video ? ' 个' : ' 张')})), elements.count.value);
  elements.modelHint.classList.toggle('blocked', !model || termsBlocked());
  if (model) {
    const scope = generationScope();
    const verified = model.verified_combinations.some(row =>
      ['operation', 'size', 'quality', 'count', 'duration', 'frame_rate'].every(key => row[key] === scope[key]));
    const source = model.manual ? '手工授权' : model.declared_capabilities.length ? '目录声明' : '配置能力';
    const terms = {verified: '已核验', expired: '已过期', unverified: '未核验'}[model.terms_status];
    const price = {verified: '已核验', expired: '已过期', unknown: '未知'}[model.pricing_status];
    elements.modelHint.textContent = [
      [source, model.async_supported ? '支持异步' : '同步返回', '单次最多 ' + max + (video ? ' 个' : ' 张')].join(' · '),
      [verified ? '当前组合已验证' : '配置组合待验证', '条款' + terms, '价目' + price].join(' · '),
    ].join('\n');
  } else {
    elements.modelHint.textContent = '当前没有可用模型，请核对目录或重新选择。';
  }
  updateControls();
}

function updateModels({preserve = false} = {}) {
  const provider = currentProvider();
  const selected = elements.model.value;
  const all = catalog.models.filter(model => model.provider_id === provider?.id);
  const modalities = [...new Set(all.map(model => model.modality))];
  options(elements.modality, modalities.map(value => ({value, label: value === 'image' ? '图片' : '视频'})),
    elements.modality.value || 'image');
  const ids = all.filter(model => model.modality === elements.modality.value).map(model => model.id);
  if (preserve && !ids.includes(selected)) ids.unshift({value: '', label: '目录已更新，请重新选择模型'});
  options(elements.model, ids, preserve ? selected : provider?.default_model);
  const time = provider?.last_success_at ? new Date(provider.last_success_at).toLocaleString('zh-CN') : '暂无';
  const state = provider?.error || (provider?.discover ? '目录连接成功' : '已加载配置目录');
  elements.directoryHint.textContent = state + ' · 最近成功 ' + time;
  elements.refreshModels.hidden = !allows(catalog, 'provider.refresh');
  updateParameters();
}

async function loadModels(refresh = false) {
  elements.refreshModels.disabled = true;
  try {
    const key = elements.provider.value;
    if (refresh && key) {
      const result = await api('/api/providers/' + encodeURIComponent(key) + '/refresh-models', {method: 'POST'});
      catalog.providers = catalog.providers.map(item => item.id === key ? result.providers[0] : item);
      catalog.models = [...catalog.models.filter(item => item.provider_id !== key), ...result.models];
      if (elements.provider.value !== key) return;
    } else {
      catalog = await api('/api/models');
      options(elements.provider, catalog.providers.map(provider => ({
        label: provider.name + ' · ' + provider.id, value: provider.id,
      })), key);
    }
    updateModels({preserve: refresh});
  } finally {
    elements.refreshModels.disabled = false;
  }
}

function setReference(asset, label) {
  referenceAsset = asset;
  elements.referencePreview.hidden = !asset;
  if (asset) {
    elements.referenceImage.src = asset.url;
    elements.referenceLabel.textContent = label || '已选择参考图';
    elements.operation.value = 'edit';
    updateParameters();
  } else {
    elements.referenceImage.removeAttribute('src');
    elements.referenceFile.value = '';
    elements.referenceLabel.textContent = '';
  }
  updateControls();
}

function renderGrantOptions(context, preferred) {
  options(elements.authorization, [
    {value: '', label: '请选择授权'},
    ...context.authorizations.map(grant => ({
      value: grant.id,
      label: grant.provider_id + ' · ' + grant.model + ' · ' + grant.size + ' · ' + grant.quality + ' · ' +
        (authorizationStatuses[grantStatus(grant)] || '不可用') + ' · ' + grant.id.slice(0, 8),
    })),
  ], preferred);
}

async function loadAuthorizations(context = selection, preferred, {passive = false} = {}) {
  if (!allows(context?.project, 'authorization.read')) return;
  const request = api(projectPath(context) + '/authorizations', passive ? passivePoll : undefined);
  context.authorizationRequest = request;
  try {
    const result = await request;
    if (selection !== context || context.authorizationRequest !== request) return;
    if (!allows(result, 'authorization.read')) throw new Error('当前账号无法读取项目授权。');
    const grants = result.authorizations.filter(grant => grant.project_id === context.project.id);
    const listChanged = JSON.stringify(grants) !== JSON.stringify(context.authorizations);
    context.authorizations = grants;
    if (!context.authorizationsReady || listChanged || preferred !== undefined) {
      renderGrantOptions(context, preferred ?? elements.authorization.value);
    }
    context.authorizationsReady = true;
    context.authorizationError = '';
    elements.projectTimeline.hidden = context.project.status !== 'active';
  } catch (error) {
    if (selection !== context || context.authorizationRequest !== request) return;
    context.authorizationsReady = false;
    context.authorizationError = '无法加载项目授权。' + error.message;
    if (error.status === 403 || error.status === 404) elements.projectTimeline.hidden = true;
  } finally {
    if (selection === context && context.authorizationRequest === request) {
      context.authorizationRequest = null;
      updateControls();
    }
  }
}

function selectProject(project) {
  selection = project ? {project, authorizations: [], authorizationsReady: false} : undefined;
  elements.projectTimeline.hidden = project?.status !== 'active';
  if (elements.projectTimeline.hidden) elements.projectTimeline.removeAttribute('href');
  else elements.projectTimeline.href = '/app#/projects/' + encodeURIComponent(project.id) + '/timeline';
  elements.authorization.replaceChildren();
  elements.grantDetails.open = false;
  elements.authorizationForm.reset();
  elements.notice.hidden = true;
  setReference(null);
  lastJobs = '';
  elements.jobs.replaceChildren();
  elements.empty.hidden = true;
  elements.jobCount.textContent = selection ? '加载中' : '请选择项目';
  if (selection) {
    void loadAuthorizations(selection);
    loadJobs().catch(error => notify(error.message, true));
  }
}

let projects = [];
async function loadProjects(preferred) {
  const result = await api('/api/projects');
  projects = result.projects;
  options(elements.project, [{value: '', label: '请选择项目'}, ...projects.map(project => ({
    value: project.id, label: project.name,
  }))], preferred);
  elements.projectSection.hidden = false;
  const canCreate = allows(sessionPermissions, 'project.create');
  elements.projectForm.hidden = !canCreate;
  elements.projectManageHint.textContent = canCreate ? '' :
    denial(sessionPermissions, 'project.create', '当前账号无法创建项目。');
  elements.projectHint.textContent = projects.length ? '' :
    (canCreate ? '请创建一个项目。' : '当前账号尚未加入可访问项目。');
  elements.project.disabled = !projects.length;
  selectProject(projects.find(project => project.id === elements.project.value));
}

function createButton(text, action) {
  const button = document.createElement('button');
  button.className = 'button';
  button.textContent = text;
  button.onclick = action;
  return button;
}

function allowButton(container, resource, action, button) {
  if (!localWorkbench && !allows(resource, action)) {
    button.disabled = true;
    const reason = document.createElement('span');
    reason.className = 'hint';
    reason.textContent = denial(resource, action, '当前账号无权执行此操作。');
    container.append(button, reason);
  } else {
    container.appendChild(button);
  }
}

async function jobAction(path) {
  try {
    await api(path, {method: 'POST'});
    lastJobs = '';
    await loadJobs();
  } catch (error) {
    notify(error.message, true);
  }
}

function renderJob(job) {
  const card = document.createElement('article');
  card.className = 'panel job';
  card.dataset.jobId = job.id;
  const heading = document.createElement('div');
  heading.className = 'job-heading';
  const name = document.createElement('div');
  name.className = 'job-title';
  name.textContent = job.request.model + ' · ' + job.request.provider_id;
  const status = document.createElement('span');
  status.className = 'status ' + job.status;
  status.textContent = statusNames[job.status] || job.status;
  heading.append(name, status);
  const prompt = document.createElement('p');
  prompt.className = 'job-prompt';
  prompt.textContent = job.request.prompt;
  const info = document.createElement('p');
  info.className = 'job-info';
  info.textContent = (job.request.operation === 'edit' ? '参考图编辑' : '文字生图') + ' · ' + job.request.size + ' · ' + job.request.quality + ' · ' + job.request.count + ' 张 · ' + new Date(job.created_at).toLocaleString('zh-CN');
  const identifier = document.createElement('p');
  identifier.className = 'job-info';
  identifier.textContent = '任务编号 ' + job.id;
  card.append(heading, prompt, info, identifier);
  if (['queued', 'running', 'waiting'].includes(job.status)) {
    const progress = document.createElement('div');
    progress.className = 'progress';
    progress.setAttribute('aria-label', '任务处理中');
    card.appendChild(progress);
  }
  if (job.error) {
    const error = document.createElement('p');
    error.className = 'job-error';
    error.textContent = job.error;
    card.appendChild(error);
  }
  if (job.assets.length) {
    const images = document.createElement('div');
    images.className = 'images' + (job.assets.length === 1 ? ' single' : '');
    job.assets.filter(asset => localWorkbench || allows(asset, 'asset.read')).forEach(asset => {
      const figure = document.createElement('figure');
      figure.className = 'output';
      const video = asset.mime.startsWith('video/');
      const image = document.createElement(video ? 'video' : 'img');
      image.src = asset.url + '?preview=1';
      if (video) {
        image.controls = true;
        image.preload = 'metadata';
        image.setAttribute('aria-label', job.request.prompt);
      } else {
        image.alt = job.request.prompt;
        image.loading = 'lazy';
      }
      const caption = document.createElement('figcaption');
      const link = document.createElement('a');
      link.href = asset.url + '?download=true';
      link.textContent = video ? '下载视频' : '下载原图';
      const edit = createButton('作为参考继续修改', () => {
        elements.provider.value = job.request.provider_id;
        elements.modality.value = job.request.modality;
        updateModels();
        elements.model.value = job.request.model;
        updateParameters();
        if (![...elements.operation.options].some(option => option.value === 'edit')) {
          notify('该模型未配置图片编辑能力', true);
          return;
        }
        setReference(asset, '生成图片 · ' + asset.id.slice(0, 8));
        elements.prompt.value = '';
        elements.prompt.focus();
        window.scrollTo({top: 0, behavior: 'smooth'});
      });
      if (localWorkbench || allows(asset, 'asset.download')) caption.appendChild(link);
      else caption.append(denial(asset, 'asset.download', '当前账号无权下载该文件。'));
      if (!video && projectAllows('job.create')) caption.appendChild(edit);
      figure.append(image, caption);
      images.appendChild(figure);
    });
    card.appendChild(images);
  }
  const actions = document.createElement('div');
  actions.className = 'job-actions';
  if (selection?.project.status === 'active' && job.event_project_id === selection.project.id && allows(job, 'job.read')) {
    const link = document.createElement('a');
    link.className = 'button';
    link.href = '/app#/jobs/' + encodeURIComponent(job.id) + '/events';
    link.textContent = '任务事件';
    actions.appendChild(link);
  }
  if (job.status === 'queued') {
    allowButton(actions, job, 'job.cancel', createButton('取消排队', () => jobAction('/api/jobs/' + job.id + '/cancel')));
  }
  if (job.can_recover) {
    allowButton(actions, job, 'job.recover', createButton('恢复保存已有结果', () => jobAction('/api/jobs/' + job.id + '/recover')));
  }
  if (job.remote_id) {
    const upstream = document.createElement('span');
    upstream.className = 'hint';
    upstream.textContent = '上游请求编号 ' + job.remote_id;
    actions.appendChild(upstream);
  }
  card.appendChild(actions);
  return card;
}

async function loadJobs({passive = false} = {}) {
  const context = selection;
  if (!context && !localWorkbench) return;
  if (jobsRequest && jobsRequest.context === context && (passive || !jobsRequest.passive)) return;
  const request = {context, passive};
  jobsRequest = request;
  try {
    const result = await api('/api/jobs', passive ? passivePoll : undefined);
    if (selection !== context || jobsRequest !== request) return;
    const jobs = localWorkbench ? result.jobs : result.jobs.filter(job => job.project_id === context.project.id);
    const serialized = JSON.stringify(jobs);
    if (lastJobs !== serialized) {
      elements.jobs.replaceChildren(...jobs.map(renderJob));
      lastJobs = serialized;
    }
    elements.empty.hidden = jobs.length > 0;
    elements.jobCount.textContent = jobs.length + ' 个任务';
  } catch (error) {
    if (selection === context && jobsRequest === request) {
      if (error.status === 403 && context) {
        elements.projectTimeline.hidden = true;
        elements.jobs.replaceChildren();
        elements.empty.hidden = true;
        elements.jobCount.textContent = '0 个任务';
        lastJobs = '';
      }
      throw error;
    }
  } finally {
    if (jobsRequest === request) jobsRequest = undefined;
  }
}

function saveRetryKeys() {
  try { sessionStorage.setItem(retryStorage, JSON.stringify([...retryKeys])); } catch {}
}

function jobPayload(scope = generationScope()) {
  const payload = {...scope, prompt: elements.prompt.value.trim()};
  if (selection) payload.project_id = selection.project.id;
  if (requiresAuthorization()) payload.authorization_id = elements.authorization.value;
  return payload;
}

function requestFingerprint(payload) {
  const input = JSON.stringify([sessionToken, payload]);
  if (formFingerprint?.input !== input) {
    const fingerprint = {input, pending: hashRequest(input)};
    formFingerprint = fingerprint;
    void fingerprint.pending.then(value => {
      fingerprint.value = value;
      if (formFingerprint === fingerprint) updateControls();
    });
  }
  return formFingerprint;
}

async function hashRequest(input) {
  const bytes = new TextEncoder().encode(input);
  const digest = await crypto.subtle.digest('SHA-256', bytes);
  return Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('');
}

function sameLegacyRequest(payload) {
  if (!localWorkbench || !legacyRetry) return false;
  try {
    const original = JSON.parse(legacyRetry.payload);
    return Object.entries(payload).every(([field, value]) => original[field] === value);
  } catch {
    return false;
  }
}

function clearLegacyRetry() {
  legacyRetry = undefined;
  try { sessionStorage.removeItem('jd-generation-request'); } catch {}
}

elements.project.onchange = () => selectProject(projects.find(project => project.id === elements.project.value));
elements.projectForm.onsubmit = async event => {
  event.preventDefault();
  if (elements.createProject.disabled || !allows(sessionPermissions, 'project.create')) return;
  const name = elements.projectName.value.trim();
  if (!name) return notify('请填写项目名称。', true);
  elements.createProject.disabled = true;
  const draft = elements.projectName.dataset;
  if (draft.name !== name) {
    draft.name = name;
    draft.key = crypto.randomUUID();
  }
  try {
    const {project} = await api('/api/projects', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name, idempotency_key: draft.key}),
    });
    delete draft.name;
    elements.projectName.value = '';
    await loadProjects(project.id);
    notify('项目已创建。');
  } catch (error) {
    notify(error.message, true);
  } finally {
    elements.createProject.disabled = false;
  }
};

elements.authorizationForm.onsubmit = async event => {
  event.preventDefault();
  const context = selection;
  if (!context || elements.createAuthorization.disabled || !allows(context.project, 'approval.budget')) return;
  const {count, reference_asset_id, duration, frame_rate, ...parameters} = generationScope();
  const expiry = new Date(elements.expiresAt.value);
  const maxImages = Number(elements.maxImages.value);
  if (!(expiry.getTime() > Date.now())) return notify('授权到期时间必须在未来。', true);
  if (maxImages < count) return notify('图片上限必须至少覆盖单次生成张数。', true);
  const scope = {count};
  if (duration) Object.assign(scope, {duration, frame_rate});
  if (reference_asset_id) scope.reference_asset_id = reference_asset_id;
  granting = true;
  updateControls();
  try {
    const {authorization} = await api(projectPath(context) + '/authorizations', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({...parameters, scope, max_calls: Number(elements.maxCalls.value), max_images: maxImages,
        expires_at: expiry.toISOString()}),
    });
    if (selection !== context) return;
    elements.grantDetails.open = false;
    await loadAuthorizations(context, authorization.id);
    if (selection === context) notify('授权已创建。');
  } catch (error) {
    if (selection === context) {
      await loadAuthorizations(context);
      if (selection === context) notify(error.message + '。请核对授权列表后再试。', true);
    }
  } finally {
    granting = false;
    updateControls();
  }
};

elements.generationForm.onsubmit = async event => {
  event.preventDefault();
  updateControls();
  if (elements.submit.disabled) return;
  const context = selection;
  const payload = jobPayload();
  if (!payload.prompt) return notify('请填写生成要求。', true);
  submitting = true;
  updateControls();
  try {
    const fingerprint = await requestFingerprint(payload).pending;
    const previousKey = retryKeys.get(fingerprint) || (sameLegacyRequest(payload) ? legacyRetry.key : undefined);
    if (!previousKey && requiresAuthorization()) {
      await loadAuthorizations(context);
      if (selection !== context) return;
      const message = context.authorizationError || grantDenial(selectedGrant(context, payload.authorization_id), payload);
      if (message) return notify(message, true);
    }
    if (selection !== context || JSON.stringify(jobPayload()) !== JSON.stringify(payload)) return;
    const key = previousKey || crypto.randomUUID();
    retryKeys.set(fingerprint, key);
    saveRetryKeys();
    if (sameLegacyRequest(payload)) clearLegacyRetry();
    let result;
    try {
      result = await api('/api/jobs', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({...payload, idempotency_key: key})});
    } catch (error) {
      if ([400, 401, 403, 404, 409, 413, 415, 422].includes(error.status)) {
        // A refusal on replay does not establish what happened to an earlier submission.
        if (!previousKey) {
          retryKeys.delete(fingerprint);
          saveRetryKeys();
        }
        if (selection === context) notify(error.message, true);
      } else if (selection === context) {
        notify('提交结果未确认。请再次提交同一请求编号以查找原任务。', true);
      }
      return;
    }
    if (selection !== context) return;
    notify(result.created ? '生成任务已提交，可在右侧查看原任务进度。' : '这份请求已提交，已返回原任务。另一次生成请点击“新建任务”。');
    await loadJobs().catch(() => {
      if (selection === context) notify('任务已确认，暂时无法刷新任务列表。', true);
    });
  } finally {
    submitting = false;
    updateControls();
  }
};
elements.referenceFile.onchange = async () => {
  const file = elements.referenceFile.files[0];
  if (!file || elements.referenceFile.disabled || !projectAllows('asset.upload')) return;
  if (file.size > 30 * 1024 * 1024) return notify('参考图超过 30 MB', true);
  const context = selection;
  const path = '/api/assets' + (context ? '?project_id=' + encodeURIComponent(context.project.id) : '');
  uploading = true;
  updateControls();
  try {
    const asset = await api(path, {method: 'POST', headers: {'Content-Type': file.type || 'application/octet-stream'}, body: file});
    if (selection !== context) return;
    setReference(asset, file.name);
    notify('参考图已上传。提交编辑时会发送给所选服务商。');
  } catch (error) {
    if (selection === context) {
      elements.referenceFile.value = '';
      notify(error.message, true);
    }
  } finally {
    uploading = false;
    updateControls();
  }
};
elements.provider.onchange = updateModels;
elements.modality.onchange = updateModels;
elements.model.onchange = updateParameters;
for (const field of ['operation', 'size', 'quality', 'count', 'duration', 'frameRate']) {
  elements[field].onchange = updateParameters;
}
elements.authorization.onchange = updateControls;
elements.prompt.oninput = updateControls;
elements.clearReference.onclick = () => setReference(null);
elements.refreshModels.onclick = () => loadModels(true).catch(error => notify(error.message, true));
elements.newTask.onclick = async () => {
  if (!sessionToken) return;
  const payload = jobPayload();
  const fingerprint = await requestFingerprint(payload).pending;
  retryKeys.delete(fingerprint);
  saveRetryKeys();
  if (sameLegacyRequest(payload)) clearLegacyRetry();
  updateControls();
  notify('已创建新的请求编号，可以提交另一份生成任务。');
  elements.prompt.focus();
};

async function initialize() {
  try {
    sessionPermissions = await api('/api/session');
    sessionToken = sessionPermissions.token;
    try {
      await loadProjects();
    } catch (error) {
      if (error.status !== 403 || error.message !== '本机模式不提供正式项目') throw error;
      localWorkbench = true;
    }
    await loadModels();
    if (localWorkbench) await loadJobs();
    window.setInterval(() => {
      updateControls();
      if (requiresAuthorization() && selection && !selection.authorizationRequest && !granting && !submitting) {
        void loadAuthorizations(selection, undefined, {passive: true});
      }
      loadJobs({passive: true}).catch(error => notify(error.message, true));
    }, 3000);
  } catch (error) {
    notify(error.message, true);
  }
}
initialize();
