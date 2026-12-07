const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const basePath = window.location.pathname.startsWith('/avito/') ? '/avito' : '';

const state = {
  projects: [], project: null, sourceFiles: [], universalFiles: [],
  batchId: null, versions: [], model: null, version: null, fileIndex: 0,
  nextEdit: null, screen: 'prepare', storage: null,
};

async function request(path, options = {}) {
  const response = await fetch(basePath + path, options);
  if (!response.ok) {
    let detail = '';
    try { detail = (await response.json()).detail || ''; } catch { /* use fallback */ }
    throw new Error(typeof detail === 'string' && detail ? detail : 'Сервер не ответил. Попробуйте снова.');
  }
  return response.status === 204 ? null : response.json();
}

function jsonOptions(data, method = 'POST') {
  return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) };
}

function showToast(message) {
  const toast = $('#toast');
  toast.textContent = message;
  toast.hidden = false;
  clearTimeout(showToast.timeout);
  showToast.timeout = setTimeout(() => { toast.hidden = true; }, 5000);
}

function setMessage(message, isError = false) {
  const el = $('#prepare-message');
  el.textContent = message;
  el.classList.toggle('error', isError);
}

function clearPreparation() {
  state.sourceFiles = [];
  state.universalFiles = [];
  state.batchId = null;
  $('#sources-input').value = '';
  $('#universal-input').value = '';
  $('#sources-result').textContent = 'Папка не выбрана';
  setMessage('');
  renderNames();
  renderUniversalOrder();
}

function showScreen(screen) {
  state.screen = screen;
  $('#screen-prepare').hidden = screen !== 'prepare';
  $('#screen-review').hidden = screen !== 'review';
  $$('.nav-item').forEach(button => button.classList.toggle('active', button.dataset.screen === screen));
  $('#model-sidebar').hidden = screen !== 'review' || !state.versions.length;
  $('#rail-help').hidden = screen === 'review';
  if (screen === 'review') renderReview();
}

function renderProjects() {
  const select = $('#project-select');
  select.replaceChildren();
  if (!state.projects.length) {
    select.add(new Option('Проектов пока нет', ''));
  } else {
    for (const project of state.projects) {
      select.add(new Option(`${project.city} · ${project.shop}`, project.id));
    }
    select.value = state.project?.id || state.projects[0].id;
  }
  const hasProject = Boolean(state.project);
  $('#no-project').hidden = hasProject;
  $('#prepare-form').hidden = !hasProject;
  $('#project-select').disabled = !state.projects.length;
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
}

async function loadProjects(preferredId = null) {
  state.projects = await request('/projects');
  const saved = preferredId || localStorage.getItem('avito-project');
  state.project = state.projects.find(project => project.id === saved) || state.projects[0] || null;
  if (state.project) localStorage.setItem('avito-project', state.project.id);
  renderProjects();
  await loadStorage();
  await loadVersions();
}

async function loadStorage() {
  state.storage = state.project ? await request(`/projects/${state.project.id}/storage`) : null;
}

async function loadVersions() {
  state.versions = state.project ? await request(`/projects/${state.project.id}/versions`) : [];
  state.version = state.versions.find(version => version.id === state.version?.id) || null;
  renderReview();
}

function sourceRows(files) {
  const rows = [];
  const seen = new Set();
  for (const file of files) {
    const path = file.webkitRelativePath || '';
    const parts = path.split('/');
    if (file.name === '.DS_Store') continue;
    if (parts.length !== 3 || !parts.every(Boolean)) {
      throw new Error('Выберите папку с папками товаров. В каждой должно быть одно главное фото.');
    }
    const model = parts[1];
    if (seen.has(model)) throw new Error(`В папке «${model}» должно быть ровно одно главное фото.`);
    seen.add(model);
    rows.push({ model, file, path: `${model}/${file.name}` });
  }
  if (!rows.length) throw new Error('В выбранной папке нет фотографий товаров.');
  return rows;
}

function folderTarget(model) {
  const wanted = model.normalize('NFC').toLocaleLowerCase('ru-RU').trim();
  return state.storage?.folder_targets?.find(target =>
    [target.key, ...target.aliases].some(alias => alias.normalize('NFC').toLocaleLowerCase('ru-RU').trim() === wanted)
  );
}

function folderTargetFromPreparedName(name) {
  if (!state.storage?.folder_targets || !state.storage?.name_template) return null;
  const marker = state.storage.name_template.split('{model}')[1]?.split('{')[0] || '';
  return state.storage.folder_targets.find(target => name.startsWith(target.key + marker)) || null;
}

function formattedFolderName(model, today) {
  if (state.storage?.name_template) {
    const [day, month] = today.split('.');
    return state.storage.name_template
      .replaceAll('{model}', model)
      .replaceAll('{shop}', state.project.shop)
      .replaceAll('{city}', state.project.city)
      .replaceAll('{date_ddmm}', `${day}${month}`);
  }
  return `${model} — ${state.project.city} — ${state.project.shop} — ${today}`;
}

function suggestedFolderName(model, usedNames, today) {
  if (state.storage?.name_template) {
    const base = formattedFolderName(folderTarget(model)?.key || model, today);
    let name = base;
    let number = 1;
    while (usedNames.has(name)) {
      name = `${base} (${number})`;
      number += 1;
    }
    usedNames.add(name);
    return name;
  }
  const base = formattedFolderName(model, today);
  let version = state.versions.filter(item => item.model === model).length + 1;
  let name = `${base} — v${version}`;
  while (usedNames.has(name)) {
    version += 1;
    name = `${base} — v${version}`;
  }
  usedNames.add(name);
  return name;
}

function renderNames() {
  const section = $('#names-section');
  section.hidden = !state.sourceFiles.length;
  const list = $('#name-list');
  list.replaceChildren();
  if (!state.sourceFiles.length) return;
  $('#model-count').textContent = `${state.sourceFiles.length} папок товаров`;
  const today = new Intl.DateTimeFormat('ru-RU', {
    day: '2-digit', month: '2-digit', year: 'numeric',
  }).format(new Date());
  const usedNames = new Set(state.versions.map(item => item.folder_name));
  for (const [index, row] of state.sourceFiles.entries()) {
    const wrapper = document.createElement('div');
    wrapper.className = 'name-row';
    const label = document.createElement('label');
    label.htmlFor = `folder-name-${index}`;
    label.textContent = row.model;
    const input = document.createElement('input');
    input.id = `folder-name-${index}`;
    input.className = 'folder-name-input';
    input.dataset.model = row.model;
    input.type = 'text';
    input.value = state.storage?.folder_targets && !folderTarget(row.model)
      ? '' : suggestedFolderName(row.model, usedNames, today);
    if (state.storage?.folder_targets) {
      input.placeholder = 'Выберите готовую папку из списка';
      const options = document.createElement('datalist');
      options.id = `folder-options-${index}`;
      input.setAttribute('list', options.id);
      for (const target of state.storage.folder_targets) {
        const option = document.createElement('option');
        option.value = formattedFolderName(target.key, today);
        options.append(option);
      }
      wrapper.append(options);
    }
    input.required = true;
    input.autocomplete = 'off';
    input.setAttribute('aria-label', `Имя готовой папки для ${row.model}`);
    wrapper.append(label, input);
    list.append(wrapper);
  }
  updateBuildButton();
}

function renderUniversalOrder() {
  $('#universal-order').hidden = !state.universalFiles.length;
  $('#universal-result').textContent = state.universalFiles.length
    ? `Выбрано фотографий: ${state.universalFiles.length}` : 'Фотографии не выбраны';
  const list = $('#universal-list');
  list.replaceChildren();
  state.universalFiles.forEach((file, index) => {
    const item = document.createElement('li');
    const number = document.createElement('span');
    number.className = 'order-index';
    number.textContent = String(index + 2).padStart(2, '0');
    const name = document.createElement('span');
    name.className = 'order-name';
    name.textContent = file.name;
    const up = document.createElement('button');
    up.type = 'button'; up.textContent = '↑'; up.disabled = index === 0;
    up.setAttribute('aria-label', `Поднять ${file.name} выше`);
    up.addEventListener('click', () => moveUniversal(index, -1));
    const down = document.createElement('button');
    down.type = 'button'; down.textContent = '↓'; down.disabled = index === state.universalFiles.length - 1;
    down.setAttribute('aria-label', `Опустить ${file.name} ниже`);
    down.addEventListener('click', () => moveUniversal(index, 1));
    item.append(number, name, up, down);
    list.append(item);
  });
  updateBuildButton();
}

function moveUniversal(index, delta) {
  [state.universalFiles[index], state.universalFiles[index + delta]] =
    [state.universalFiles[index + delta], state.universalFiles[index]];
  renderUniversalOrder();
}

function updateBuildButton() {
  $('#build-button').disabled = !state.project || !state.sourceFiles.length || !state.universalFiles.length;
}

function validateNames() {
  const names = {};
  for (const input of $$('.folder-name-input')) {
    const value = input.value.trim();
    if (!value) throw new Error(`Укажите имя готовой папки для «${input.dataset.model}».`);
    if (value.includes('/') || value.includes('\\')) throw new Error('Имя папки не должно содержать косую черту.');
    names[input.dataset.model] = value;
  }
  if (new Set(Object.values(names)).size !== Object.keys(names).length) {
    throw new Error('Готовые папки должны иметь разные имена.');
  }
  return names;
}

async function buildFolders(event) {
  event.preventDefault();
  if (!state.project) return;
  const button = $('#build-button');
  try {
    const names = validateNames();
    button.disabled = true;
    setMessage('Загружаем фотографии и формируем папки…');
    if (!state.batchId) {
      const data = new FormData();
      const paths = [];
      for (const row of state.sourceFiles) {
        data.append('sources', row.file, row.file.name);
        paths.push(row.path);
      }
      data.append('source_paths', JSON.stringify(paths));
      for (const file of state.universalFiles) data.append('universal', file, file.name);
      data.append('universal_order', JSON.stringify(state.universalFiles.map(file => file.name)));
      const batch = await request(`/projects/${state.project.id}/batches/files`, { method: 'POST', body: data });
      state.batchId = batch.id;
    }
    const built = await request(`/batches/${state.batchId}/versions`, jsonOptions({ names }));
    state.model = built[0].model;
    state.version = built[0];
    state.fileIndex = 0;
    state.batchId = null;
    setMessage('Папки сформированы. Проверьте фотографии.');
    await loadVersions();
    showScreen('review');
    showToast('Папки сформированы. Проверьте фотографии.');
  } catch (error) {
    setMessage(error.message, true);
  } finally {
    updateBuildButton();
  }
}

function modelsInProject() {
  return [...new Set(state.versions.map(version => version.model))];
}

function photoCount(count) {
  const form = count % 10 === 1 && count % 100 !== 11 ? 'фотография' :
    [2, 3, 4].includes(count % 10) && ![12, 13, 14].includes(count % 100) ? 'фотографии' : 'фотографий';
  return `${count} ${form}`;
}

function versionsForModel(model) {
  return state.versions.filter(version => version.model === model).reverse();
}

function renderModelSidebar() {
  const list = $('#model-list');
  list.replaceChildren();
  for (const model of modelsInProject()) {
    const latest = versionsForModel(model)[0];
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'model';
    button.classList.toggle('active', model === state.model);
    button.innerHTML = `<strong>${escapeHtml(model)}</strong><small>${photoCount(latest.files.length)}</small>`;
    if (model === state.model) button.setAttribute('aria-current', 'true');
    button.addEventListener('click', () => {
      state.model = model; state.version = latest; state.fileIndex = 0; renderReview();
    });
    list.append(button);
  }
}

function renderReview() {
  const hasVersions = state.versions.length > 0;
  $('#no-versions').hidden = hasVersions;
  $('#review-content').hidden = !hasVersions;
  $('#model-sidebar').hidden = state.screen !== 'review' || !hasVersions;
  if (!hasVersions) return;
  if (!state.model || !modelsInProject().includes(state.model)) state.model = modelsInProject()[0];
  const available = versionsForModel(state.model);
  if (!state.version || state.version.model !== state.model ||
      !available.some(version => version.id === state.version.id)) state.version = available[0];
  if (state.fileIndex >= state.version.files.length) state.fileIndex = 0;
  renderModelSidebar();
  $('#review-title').textContent = state.model;
  $('#version-control').hidden = available.length === 1;
  const select = $('#version-select');
  select.replaceChildren();
  for (const [index, version] of available.entries()) {
    select.add(new Option(index === 0 ? 'Последняя версия' : `Предыдущая версия ${available.length - index}`, version.id));
  }
  select.value = state.version.id;
  $('#folder-exact-name').textContent = state.version.folder_name;
  const publish = $('#publish-folder');
  const publishStatus = $('#publish-status');
  const enabled = Boolean(state.storage?.enabled);
  const publication = state.version.publication;
  const isTest = state.storage?.mode === 'test';
  const sheetPending = Boolean(state.storage?.sheet_enabled && publication?.status === 'complete' && !state.version.sheet_sync);
  publish.hidden = !enabled;
  publish.textContent = sheetPending ? (isTest ? 'Записать имя в тестовую таблицу' : 'Записать имя в таблицу')
    : isTest ? 'Отправить в тестовое облако' : 'Отправить в облако';
  publish.disabled = Boolean(publication && !sheetPending);
  publishStatus.hidden = !enabled;
  publishStatus.className = 'publish-status';
  if (publication?.status === 'complete') {
    if (state.version.sheet_sync) {
      publishStatus.textContent = isTest
        ? 'Папка в тестовом облаке. Точное имя записано в тестовую таблицу.'
        : 'Папка в облаке. Точное имя записано в таблицу.';
      publishStatus.classList.add('complete');
    } else {
      publishStatus.textContent = 'Папка на диске. Имя в Google-таблицу ещё не записано.';
      publishStatus.classList.add('error');
    }
  } else if (publication) {
    publishStatus.textContent = 'Загрузка не завершена. Для повторной отправки нужна проверка папки на диске.';
    publishStatus.classList.add('error');
  } else {
    publishStatus.textContent = state.storage?.mode === 'test'
      ? 'После проверки фото отправьте эту версию в отдельную тестовую папку на диске.'
      : 'После проверки фото отправьте эту версию на диск.';
  }
  renderFile();
}

async function publishFolder() {
  if (!state.version || !state.storage?.enabled) return;
  const syncOnly = state.version.publication?.status === 'complete'
    && state.storage?.sheet_enabled && !state.version.sheet_sync;
  if (state.version.publication && !syncOnly) return;
  const button = $('#publish-folder');
  button.disabled = true;
  $('#publish-status').textContent = syncOnly ? 'Записываем имя в таблицу…' : 'Отправляем папку на диск…';
  try {
    await request(`/versions/${state.version.id}/${syncOnly ? 'sync-sheet' : 'publish'}`, { method: 'POST' });
    await loadVersions();
    showToast(state.version.sheet_sync ? (state.storage.mode === 'test'
      ? 'Папка в тестовом облаке, имя записано в таблицу.' : 'Папка в облаке, имя записано в таблицу.')
      : 'Папка отправлена на диск. Имя в таблицу пока не записано.');
  } catch (error) {
    await loadVersions();
    showToast(error.message);
  }
}

function fileUrl(versionId, filename) {
  return `${basePath}/versions/${versionId}/files/${encodeURIComponent(filename)}?t=${Date.now()}`;
}

function renderFile() {
  const version = state.version;
  if (!version) return;
  const filename = version.files[state.fileIndex];
  const total = version.files.length;
  const index = String(state.fileIndex + 1).padStart(2, '0');
  $('#viewer-count').textContent = photoCount(total);
  $('#stage-image').src = fileUrl(version.id, filename);
  $('#stage-image').alt = `${state.fileIndex === 0 ? 'Главное' : 'Дополнительное'} фото товара ${state.model}`;
  $('#stage-indicator').textContent = state.fileIndex === 0 ? 'Главное фото' : 'Дополнительное фото';
  $('#stage-count').textContent = `${state.fileIndex + 1} / ${total}`;
  $('#file-index').textContent = `Фото ${state.fileIndex + 1} из ${total}`;
  $('#file-title').textContent = filename;
  $('#file-kind').textContent = state.fileIndex === 0
    ? 'Главное фото — первое в готовой папке.'
    : 'Дополнительное фото — добавлено после главного.';
  const strip = $('#filmstrip');
  strip.replaceChildren();
  version.files.forEach((name, i) => {
    const button = document.createElement('button');
    button.type = 'button'; button.className = 'thumb';
    button.classList.toggle('active', i === state.fileIndex);
    button.setAttribute('aria-pressed', String(i === state.fileIndex));
    const thumb = document.createElement('img');
    thumb.className = 'thumb-image'; thumb.alt = '';
    thumb.loading = i < 4 ? 'eager' : 'lazy';
    thumb.src = fileUrl(version.id, name);
    const label = document.createElement('span');
    const count = document.createElement('span');
    count.className = 'thumb-number';
    count.textContent = i === 0 ? '1 · Главное' : `${i + 1} · Дополнительное`;
    const title = document.createElement('strong'); title.textContent = name;
    label.append(count, title); button.append(thumb, label);
    button.addEventListener('click', () => { state.fileIndex = i; renderFile(); });
    strip.append(button);
  });
}

async function ensureEditable(afterCreation) {
  const hasChild = state.versions.some(version => version.parent_id === state.version.id);
  if (state.version.parent_id && !hasChild && !state.version.publication) return afterCreation();
  state.nextEdit = afterCreation;
  const today = new Intl.DateTimeFormat('ru-RU', {
    day: '2-digit', month: '2-digit', year: 'numeric',
  }).format(new Date());
  $('#revision-name').value = suggestedFolderName(
    folderTargetFromPreparedName(state.version.folder_name)?.key || state.model,
    new Set(state.versions.map(version => version.folder_name)), today,
  );
  $('#revision-error').textContent = '';
  $('#revision-dialog').showModal();
  $('#revision-name').focus();
}

async function createRevision(event) {
  event.preventDefault();
  const name = $('#revision-name').value.trim();
  if (!name || name.includes('/') || name.includes('\\')) {
    $('#revision-error').textContent = 'Укажите новое имя папки без косой черты.';
    return;
  }
  try {
    const result = await request(`/versions/${state.version.id}/revisions`, jsonOptions({ folder_name: name }));
    state.version = result;
    state.versions.push(result);
    $('#revision-dialog').close();
    renderReview();
    const next = state.nextEdit;
    state.nextEdit = null;
    if (next) await next();
  } catch (error) {
    $('#revision-error').textContent = error.message;
  }
}

async function replacePhoto(file) {
  if (!file) return;
  if (!file.type.startsWith('image/')) {
    showToast('Выберите фотографию.'); return;
  }
  const oldName = state.version.files[state.fileIndex];
  await ensureEditable(async () => {
    try {
      const body = new FormData(); body.append('photo', file, file.name);
      const updated = await request(`/versions/${state.version.id}/files/${encodeURIComponent(oldName)}`,
                                    { method: 'PUT', body });
      state.version = updated;
      state.versions = state.versions.map(version => version.id === updated.id ? updated : version);
      renderReview(); showToast('Фото заменено в новой версии папки.');
    } catch (error) { showToast(error.message); }
  });
}

async function renamePhoto(event) {
  event.preventDefault();
  const oldName = state.version.files[state.fileIndex];
  const newName = $('#new-file-name').value.trim();
  if (!newName || newName.includes('/') || newName.includes('\\')) {
    $('#rename-error').textContent = 'Укажите имя файла без косой черты.'; return;
  }
  $('#rename-dialog').close();
  await ensureEditable(async () => {
    try {
      const updated = await request(`/versions/${state.version.id}/files/${encodeURIComponent(oldName)}/rename`,
                                    jsonOptions({ new_name: newName }));
      state.version = updated;
      state.versions = state.versions.map(version => version.id === updated.id ? updated : version);
      state.fileIndex = Math.max(0, updated.files.indexOf(newName));
      renderReview(); showToast('Файл переименован в новой версии папки.');
    } catch (error) { showToast(error.message); }
  });
}

function wireEvents() {
  $('#new-project').addEventListener('click', () => $('#project-dialog').showModal());
  $('#create-first-project').addEventListener('click', () => $('#project-dialog').showModal());
  $$('[data-close]').forEach(button => button.addEventListener('click', () => {
    $(`#${button.dataset.close}`).close();
  }));
  $('#project-form').addEventListener('submit', async event => {
    event.preventDefault(); $('#project-error').textContent = '';
    try {
      const project = await request('/projects', jsonOptions({
        city: $('#city-input').value.trim(), shop: $('#shop-input').value.trim(),
        sheet_url: $('#sheet-input').value.trim(),
      }));
      $('#project-dialog').close(); $('#project-form').reset();
      clearPreparation();
      state.model = null; state.version = null;
      await loadProjects(project.id); showScreen('prepare');
      showToast('Проект создан. Теперь выберите фотографии.');
    } catch (error) { $('#project-error').textContent = error.message; }
  });
  $('#project-select').addEventListener('change', async event => {
    state.project = state.projects.find(project => project.id === event.target.value) || null;
    state.model = null; state.version = null;
    clearPreparation();
    if (state.project) localStorage.setItem('avito-project', state.project.id);
    renderProjects(); await loadStorage(); await loadVersions(); showScreen('prepare');
  });
  $$('.nav-item').forEach(button => button.addEventListener('click', () => showScreen(button.dataset.screen)));
  $('#go-prepare').addEventListener('click', () => showScreen('prepare'));
  $('#sources-input').addEventListener('change', event => {
    try {
      state.sourceFiles = sourceRows([...event.target.files]);
      state.batchId = null;
      $('#sources-result').textContent = `Найдено папок товаров: ${state.sourceFiles.length}`;
      setMessage(''); renderNames();
    } catch (error) {
      state.sourceFiles = []; state.batchId = null;
      $('#sources-result').textContent = 'Папка не выбрана';
      setMessage(error.message, true); renderNames();
    }
  });
  $('#universal-input').addEventListener('change', event => {
    const files = [...event.target.files];
    if (new Set(files.map(file => file.name)).size !== files.length) {
      state.universalFiles = []; state.batchId = null;
      setMessage('Дополнительные фотографии должны иметь разные имена.', true);
    } else { state.universalFiles = files; state.batchId = null; setMessage(''); }
    renderUniversalOrder();
  });
  $('#prepare-form').addEventListener('submit', buildFolders);
  $('#version-select').addEventListener('change', event => {
    state.version = state.versions.find(version => version.id === event.target.value) || state.version;
    state.fileIndex = 0; renderReview();
  });
  $('#download-folder').addEventListener('click', () => {
    if (state.version) window.location.href = `${basePath}/versions/${state.version.id}/download`;
  });
  $('#publish-folder').addEventListener('click', publishFolder);
  $('#replace-photo').addEventListener('click', () => $('#replacement-input').click());
  $('#replacement-input').addEventListener('change', async event => {
    await replacePhoto(event.target.files?.[0]); event.target.value = '';
  });
  $('#rename-photo').addEventListener('click', () => {
    $('#rename-error').textContent = '';
    $('#new-file-name').value = state.version.files[state.fileIndex];
    $('#rename-dialog').showModal(); $('#new-file-name').select();
  });
  $('#rename-form').addEventListener('submit', renamePhoto);
  $('#revision-form').addEventListener('submit', createRevision);
}

wireEvents();
loadProjects().then(() => showScreen('prepare')).catch(error => showToast(error.message));
