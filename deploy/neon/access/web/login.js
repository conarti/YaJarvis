'use strict';

// Read and remove the enrollment secret before starting any asynchronous work.
let enrollmentToken = null;
let invalidEnrollment = false;
let showLogout = false;
(() => {
  const fragment = location.hash;
  if (fragment) history.replaceState(null, '', location.pathname + location.search);
  const match = /^#enroll=([A-Za-z0-9_-]{43})$/.exec(fragment);
  if (match) enrollmentToken = match[1];
  invalidEnrollment = fragment.startsWith('#enroll') && !match;
  showLogout = fragment === '#logout';
})();

const action = document.getElementById('action');
const actionLabel = document.getElementById('action-label');
const status = document.getElementById('status');
const logout = document.getElementById('logout');
const registering = enrollmentToken !== null;
const operation = registering ? 'register' : 'login';
let options = null;
let preparedAt = 0;
let busy = false;
let terminal = invalidEnrollment;

function announce(message, error = false) {
  status.textContent = message;
  status.classList.toggle('error', error);
}

function decode(value) {
  const base64 = value.replace(/-/g, '+').replace(/_/g, '/');
  const binary = atob(base64 + '='.repeat((4 - base64.length % 4) % 4));
  return Uint8Array.from(binary, char => char.charCodeAt(0)).buffer;
}

function encode(value) {
  const bytes = ArrayBuffer.isView(value)
    ? new Uint8Array(value.buffer, value.byteOffset, value.byteLength)
    : new Uint8Array(value);
  let binary = '';
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function extensionInputs(extensions) {
  if (!extensions) return;
  if (extensions.credBlob) extensions.credBlob = decode(extensions.credBlob);
  if (extensions.largeBlob && extensions.largeBlob.write) {
    extensions.largeBlob.write = decode(extensions.largeBlob.write);
  }
  const convertSalts = salts => {
    for (const key of ['first', 'second', 'salt1', 'salt2']) {
      if (typeof salts[key] === 'string') salts[key] = decode(salts[key]);
    }
  };
  if (extensions.prf) {
    if (extensions.prf.eval) convertSalts(extensions.prf.eval);
    for (const salts of Object.values(extensions.prf.evalByCredential || {})) convertSalts(salts);
  }
  if (extensions.hmacGetSecret) convertSalts(extensions.hmacGetSecret);
}

function parseOptions(publicKey) {
  if (registering && typeof PublicKeyCredential.parseCreationOptionsFromJSON === 'function') {
    return PublicKeyCredential.parseCreationOptionsFromJSON(publicKey);
  }
  if (!registering && typeof PublicKeyCredential.parseRequestOptionsFromJSON === 'function') {
    return PublicKeyCredential.parseRequestOptionsFromJSON(publicKey);
  }
  publicKey.challenge = decode(publicKey.challenge);
  if (registering) publicKey.user.id = decode(publicKey.user.id);
  for (const field of ['excludeCredentials', 'allowCredentials']) {
    for (const credential of publicKey[field] || []) credential.id = decode(credential.id);
  }
  extensionInputs(publicKey.extensions);
  return publicKey;
}

function serializeExtensions(value) {
  if (value instanceof ArrayBuffer || ArrayBuffer.isView(value)) return encode(value);
  if (Array.isArray(value)) return value.map(serializeExtensions);
  if (value && typeof value === 'object') {
    return Object.fromEntries(Object.entries(value).map(([key, item]) => [key, serializeExtensions(item)]));
  }
  return value;
}

function serializeCredential(credential) {
  if (typeof credential.toJSON === 'function') return credential.toJSON();
  const response = { clientDataJSON: encode(credential.response.clientDataJSON) };
  for (const field of ['attestationObject', 'authenticatorData', 'signature', 'userHandle']) {
    if (credential.response[field] != null) response[field] = encode(credential.response[field]);
  }
  if (typeof credential.response.getTransports === 'function') {
    response.transports = credential.response.getTransports();
  }
  return {
    id: credential.id,
    rawId: encode(credential.rawId),
    type: credential.type,
    authenticatorAttachment: credential.authenticatorAttachment || null,
    response,
    clientExtensionResults: serializeExtensions(credential.getClientExtensionResults()),
  };
}

async function post(path, body) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    const response = await fetch('/_access/' + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'application/json' },
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      signal: controller.signal,
      body: JSON.stringify(body),
    });
    if (!response.ok) {
      const error = new Error('Request failed');
      error.status = response.status;
      throw error;
    }
    return await response.json();
  } finally {
    clearTimeout(timeout);
  }
}

function errorMessage(error) {
  if (error.status === 409) {
    return registering ? 'Время подтверждения истекло. Подготовьте новый запрос.' : 'Завершите создание ключа в другой вкладке или повторите вход через несколько минут.';
  }
  if (error.status === 401 || error.status === 403 || error.status === 410) {
    if (registering) {
      terminal = true;
      enrollmentToken = null;
      return 'Ссылка недействительна или срок её действия истёк. Получите новую ссылку регистрации.';
    }
    return 'Не удалось подтвердить ключ. Используйте ключ доступа к этой колонке и попробуйте ещё раз.';
  }
  if (error.status === 429) return 'Слишком много попыток. Подождите немного и повторите вход.';
  if (error.name === 'NotAllowedError' || error.name === 'AbortError') {
    return 'Действие отменено или время ожидания истекло. Можно попробовать ещё раз.';
  }
  if (error.name === 'InvalidStateError') return 'Такой ключ уже есть на устройстве. Откройте страницу входа и используйте его.';
  if (error.name === 'NotSupportedError' || error.name === 'SecurityError') {
    return 'Не удалось открыть ключ доступа. Откройте эту страницу в Safari или другом современном браузере по HTTPS.';
  }
  return 'Не удалось связаться со службой входа. Проверьте соединение и повторите попытку.';
}

async function prepare(message) {
  busy = true;
  action.disabled = true;
  options = null;
  try {
    const result = await post(operation + '/begin', registering ? { token: enrollmentToken } : {});
    options = parseOptions(result.publicKey);
    preparedAt = Date.now();
    actionLabel.textContent = registering ? 'Создать ключ доступа' : 'Войти с ключом доступа';
    announce(message || '');
  } catch (error) {
    announce(errorMessage(error), true);
    actionLabel.textContent = 'Попробовать ещё раз';
  } finally {
    busy = false;
    action.disabled = terminal;
  }
}

// Options are prepared ahead of the gesture: Safari can open its passkey sheet
// directly inside the click handler, without a network await consuming activation.
action.addEventListener('click', async () => {
  if (busy || terminal) return;
  if (!options || Date.now() - preparedAt > (options.timeout || 60000)) {
    await prepare('Вход подготовлен заново. Нажмите кнопку ещё раз.');
    return;
  }
  busy = true;
  action.disabled = true;
  announce(registering ? 'Сохраните ключ в открывшемся окне…' : 'Подтвердите вход в открывшемся окне…');
  try {
    const pending = registering
      ? navigator.credentials.create({ publicKey: options })
      : navigator.credentials.get({ publicKey: options });
    options = null;
    const credential = await pending;
    if (!credential) throw new DOMException('No credential', 'NotAllowedError');
    const result = await post(operation + '/finish', serializeCredential(credential));
    if (result.ok !== true) throw new Error('Unexpected response');
    enrollmentToken = null;
    announce('Готово. Открываем панель…');
    location.replace('/');
  } catch (error) {
    const message = errorMessage(error);
    busy = false;
    announce(message, true);
    actionLabel.textContent = 'Попробовать ещё раз';
    action.disabled = terminal;
  }
});

logout.addEventListener('click', async () => {
  if (busy) return;
  busy = true;
  logout.disabled = true;
  action.disabled = true;
  options = null;
  try {
    const result = await post('logout', {});
    if (result.ok !== true) throw new Error('Unexpected response');
    document.getElementById('logout-section').hidden = true;
    await prepare('Вы вышли на этом устройстве. Для нового входа нажмите кнопку.');
  } catch (error) {
    announce(errorMessage(error), true);
    busy = false;
    logout.disabled = false;
    action.disabled = terminal;
  }
});

if (registering) {
  document.title = 'Новый ключ доступа · Миди';
  document.getElementById('eyebrow').textContent = 'ПЕРВОЕ ПОДКЛЮЧЕНИЕ';
  document.getElementById('title').textContent = 'Ключ для Миди';
  document.getElementById('description').textContent = 'Сохраните ключ для входа в панель. Пароль Джарвиса останется прежним.';
  document.getElementById('guidance').textContent = 'На iPhone и Mac выберите «Пароли» Apple, чтобы ключ синхронизировался через iCloud и был доступен на ваших устройствах.';
  actionLabel.textContent = 'Создать ключ доступа';
}
document.getElementById('logout-section').hidden = !showLogout;
if (invalidEnrollment) {
  announce('Ссылка регистрации повреждена. Получите новую ссылку и откройте её целиком.', true);
} else if (!window.isSecureContext || !window.PublicKeyCredential || !navigator.credentials) {
  terminal = true;
  enrollmentToken = null;
  announce('Для ключей доступа откройте эту страницу по HTTPS в Safari или другом современном браузере.', true);
} else {
  prepare();
}
