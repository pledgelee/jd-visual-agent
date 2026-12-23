const elements = Object.fromEntries([...document.querySelectorAll('[id]')].map(element => [element.id, element]));
const statusNames = {queued: '排队中', running: '生成中', waiting: '等待上游', succeeded: '已完成', failed: '失败', uncertain: '待核对', save_failed: '保存待恢复', cancelled: '已取消'};
let catalog = {providers: [], models: []};
let sessionToken;
let referenceAsset;
let submitting = false;
let uploading = false;
let lastJobs = '';
let loadingJobs = false;
let pendingRequest;
try { pendingRequest = JSON.parse(sessionStorage.getItem('jd-generation-request')); } catch {}

function notify(message, error = false) {
  elements.notice.textContent = message;
  elements.notice.className = error ? 'notice error' : 'notice';
  elements.notice.hidden = false;
}

async function api(path, options = {}) {
  const response = await fetch(path, {...options, headers: {'X-JD-Session': sessionToken || '', ...options.headers}});
  if (!response.ok) {
    let message = '请求失败，请稍后重试';
    try {
      const body = await response.json();
      message = typeof body.detail === 'string' ? body.detail : '请求参数未通过检查';
    } catch {}
    throw new Error(message);
  }
  return response.json();
}

function options(select, values, preferred) {
  select.replaceChildren(...values.map(value => new Option(value.label || value, value.value || value)));
  if ([...select.options].some(option => option.value === preferred)) select.value = preferred;
}

function currentModel() {
  return catalog.models.find(model => model.provider_id === elements.provider.value && model.id === elements.model.value);
}

function updateParameters() {
  const model = currentModel();
  const oldOperation = elements.operation.value;
  options(elements.operation, (model?.operations || []).map(value => ({value, label: value === 'edit' ? '参考图编辑' : '文字生图'})), oldOperation);
  options(elements.size, model?.sizes || [], elements.size.value || '1024x1024');
  options(elements.quality, model?.qualities || [], elements.quality.value || 'low');
  elements.referenceArea.hidden = elements.operation.value !== 'edit';
  elements.submit.disabled = !model || submitting || uploading;
  elements.newTask.disabled = submitting || uploading;
  elements.modelHint.textContent = model ? '目录来自当前服务商令牌权限。上游可用性和参数范围以实际响应为准。' : '当前没有可调用的模型，请检查服务商目录或配置。';
}

function updateModels() {
  const provider = catalog.providers.find(item => item.id === elements.provider.value);
  const selected = elements.model.value;
  const models = catalog.models.filter(model => model.provider_id === elements.provider.value && model.modality === elements.modality.value);
  options(elements.model, models.map(model => model.id), models.some(model => model.id === selected) ? selected : provider?.default_model);
  updateParameters();
  if (provider?.error) notify(provider.error, true);
}

async function loadModels(refresh = false) {
  elements.refreshModels.disabled = true;
  try {
    catalog = await api('/api/models' + (refresh ? '?refresh=true' : ''));
    const selectedProvider = elements.provider.value;
    options(elements.provider, catalog.providers.map(provider => ({label: provider.name, value: provider.id})), selectedProvider);
    const modalities = [...new Set(catalog.models.map(model => model.modality))];
    options(elements.modality, modalities.map(value => ({value, label: value === 'image' ? '图片' : '视频'})), elements.modality.value || 'image');
    updateModels();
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
  } else {
    elements.referenceImage.removeAttribute('src');
    elements.referenceFile.value = '';
  }
  elements.referenceArea.hidden = elements.operation.value !== 'edit';
}

function createButton(text, action) {
  const button = document.createElement('button');
  button.className = 'button';
  button.textContent = text;
  button.onclick = action;
  return button;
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
    job.assets.forEach(asset => {
      const figure = document.createElement('figure');
      figure.className = 'output';
      const video = asset.mime.startsWith('video/');
      const image = document.createElement(video ? 'video' : 'img');
      image.src = asset.url;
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
      caption.appendChild(link);
      if (!video) caption.appendChild(edit);
      figure.append(image, caption);
      images.appendChild(figure);
    });
    card.appendChild(images);
  }
  const actions = document.createElement('div');
  actions.className = 'job-actions';
  if (job.status === 'queued') actions.appendChild(createButton('取消排队', () => jobAction('/api/jobs/' + job.id + '/cancel')));
  if (job.can_recover) actions.appendChild(createButton('恢复保存已有结果', () => jobAction('/api/jobs/' + job.id + '/recover')));
  if (job.remote_id) {
    const upstream = document.createElement('span');
    upstream.className = 'hint';
    upstream.textContent = '上游请求编号 ' + job.remote_id;
    actions.appendChild(upstream);
  }
  card.appendChild(actions);
  return card;
}

async function loadJobs() {
  if (loadingJobs) return;
  loadingJobs = true;
  try {
    const result = await api('/api/jobs');
    const serialized = JSON.stringify(result.jobs);
    if (lastJobs !== serialized) {
      elements.jobs.replaceChildren(...result.jobs.map(renderJob));
      lastJobs = serialized;
    }
    elements.empty.hidden = result.jobs.length > 0;
    elements.jobCount.textContent = result.jobs.length + ' 个任务';
  } finally {
    loadingJobs = false;
  }
}

elements.generationForm.onsubmit = async event => {
  event.preventDefault();
  if (submitting || uploading || !currentModel()) return;
  if (elements.operation.value === 'edit' && !referenceAsset) {
    notify('请先上传或选择一张参考图', true);
    return;
  }
  submitting = true;
  updateParameters();
  try {
    const payload = {
      provider_id: elements.provider.value, model: elements.model.value, modality: elements.modality.value,
      operation: elements.operation.value, prompt: elements.prompt.value.trim(), size: elements.size.value,
      quality: elements.quality.value, count: Number(elements.count.value), reference_asset_id: elements.operation.value === 'edit' ? referenceAsset.id : null,
    };
    const serialized = JSON.stringify(payload);
    const key = pendingRequest?.payload === serialized ? pendingRequest.key : crypto.randomUUID();
    pendingRequest = {payload: serialized, key};
    try { sessionStorage.setItem('jd-generation-request', JSON.stringify(pendingRequest)); } catch {}
    const result = await api('/api/jobs', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({...payload, idempotency_key: key})});
    notify(result.created ? '生成任务已提交，可在右侧查看原任务进度。' : '这份请求已提交，已返回原任务。另一次生成请点击“新建任务”。');
    await loadJobs();
  } catch (error) {
    notify(error.message + '。若连接中断，可再次提交同一请求编号以查找原任务。', true);
  } finally {
    submitting = false;
    updateParameters();
  }
};
elements.referenceFile.onchange = async () => {
  const file = elements.referenceFile.files[0];
  if (!file) return;
  if (file.size > 30 * 1024 * 1024) return notify('参考图超过 30 MB', true);
  uploading = true;
  updateParameters();
  try {
    const asset = await api('/api/assets', {method: 'POST', headers: {'Content-Type': file.type || 'application/octet-stream'}, body: file});
    setReference(asset, file.name);
    notify('参考图已上传。提交编辑时会发送给所选服务商。');
  } catch (error) {
    notify(error.message, true);
  } finally {
    uploading = false;
    updateParameters();
  }
};
elements.provider.onchange = updateModels;
elements.modality.onchange = updateModels;
elements.model.onchange = updateParameters;
elements.operation.onchange = () => { elements.referenceArea.hidden = elements.operation.value !== 'edit'; };
elements.clearReference.onclick = () => setReference(null);
elements.refreshModels.onclick = () => loadModels(true).catch(error => notify(error.message, true));
elements.newTask.onclick = () => {
  pendingRequest = null;
  try { sessionStorage.removeItem('jd-generation-request'); } catch {}
  notify('已创建新的请求编号，可以提交另一份生成任务。');
  elements.prompt.focus();
};

async function initialize() {
  try {
    sessionToken = (await api('/api/session')).token;
    await Promise.all([loadModels(), loadJobs()]);
    window.setInterval(() => loadJobs().catch(error => notify(error.message, true)), 3000);
  } catch (error) {
    notify(error.message, true);
  }
}
initialize();
