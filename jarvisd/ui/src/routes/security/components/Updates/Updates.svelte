<script>
  import SettingSelect from "#components/SettingSelect.svelte";
  import { onMount } from "svelte";
  import { api, icon, toast, upload, waitRestart } from "#helpers/core.js";
  import { renderMarkdown } from "#helpers/markdown.js";
  import styles from "./Updates.module.css";

  const controller = new AbortController();
  const { signal } = controller;
  let update = $state.raw(null);
  let loadError = $state("");
  let pending = $state("");
  let confirmation = $state("");
  let confirmationError = $state(false);
  let familyIntent = $state.raw(null);
  let monitoring = false;
  const intentKey = "family-stable-confirmation";

  function rememberIntent(value) {
    familyIntent = value;
    try {
      if (value) sessionStorage.setItem(intentKey, JSON.stringify(value));
      else sessionStorage.removeItem(intentKey);
    } catch { /* Current tab can still monitor without browser storage. */ }
  }

  async function monitorFamily() {
    if (monitoring || signal.aborted) return;
    monitoring = true;
    try {
      while (familyIntent && !signal.aborted) {
        const intent = familyIntent;
        if (Date.now() - intent.started > 15 * 60 * 1000) {
          confirmation = "Результат не подтверждён. Проверьте состояние колонки перед повторной установкой.";
          confirmationError = true;
          break;
        }
        try {
          const health = await api("GET", "/healthz", undefined, { signal });
          const actual = await api("GET", "/api/update", undefined, { signal });
          if (familyIntent !== intent || signal.aborted) continue;
          update = actual;
          const tx = actual.stable?.transaction;
          const state = actual.stable?.state;
          const restarted = !!intent.instance && !!health.instance_id && intent.instance !== health.instance_id && health.ready === true;
          const sameTransaction = String(tx?.release_id) === intent.transaction;
          const correctRelease = String(state?.installed_release_id) === intent.release;
          if (intent.operation === "install" && sameTransaction && (tx?.phase === "rolled_back" || state?.quarantined?.some(id => String(id) === intent.release))) {
            confirmation = "Выпуск отклонён. Колонка вернулась к предыдущему комплекту.";
            confirmationError = true;
            rememberIntent(null);
            break;
          }
          const finalPhase = intent.operation === "rollback" ? "rolled_back" : "committed";
          const versionMatches = !intent.version || (health.version === intent.version && actual.version === intent.version);
          if (restarted && sameTransaction && correctRelease && versionMatches && tx?.phase === finalPhase) {
            confirmation = intent.operation === "rollback" ? "Возврат к предыдущему выпуску подтверждён." : "Установка Stable подтверждена. Проверка стабильности завершена.";
            confirmationError = false;
            rememberIntent(null);
            break;
          }
          confirmation = restarted && sameTransaction && tx?.phase === "probation"
            ? "Новая версия запущена. Идёт проверка стабильности, выпуск ещё не подтверждён."
            : "Ожидаю новый запуск и подтверждение выбранного выпуска. Результат пока не подтверждён.";
          confirmationError = false;
        } catch {
          if (!signal.aborted) {
            confirmation = "Нет подтверждения от колонки. После восстановления связи или входа проверка продолжится.";
            confirmationError = true;
          }
        }
        await new Promise(resolve => setTimeout(resolve, 3000));
      }
    } finally { monitoring = false; }
  }

  async function startFamily(operation) {
    const health = await api("GET", "/healthz", undefined, { signal });
    const tx = update.stable?.transaction;
    const release = operation === "install" ? update.release_id : tx?.previous_release_id;
    if (release === undefined || release === null || !health.instance_id) throw new Error("Не удалось определить исходное состояние выпуска. Обновите состояние панели.");
    rememberIntent({ operation, release: String(release), transaction: String(operation === "install" ? release : tx?.release_id), version: operation === "install" ? update.latest : null, instance: health.instance_id, started: Date.now() });
    confirmation = "Установка запрошена. Ожидаю подтверждение от колонки.";
    confirmationError = false;
    try {
      const target = operation === "install" ? "/api/update/install?release_id=" + encodeURIComponent(release) : "/api/update/rollback";
      await api("POST", target);
    } catch {
      confirmation = "Ответ на запрос не получен или запрос отклонён. Проверяю фактическое состояние без повторной установки.";
      confirmationError = true;
    }
    void monitorFamily();
  }


  const AUTO = [
    ["auto", "Ядро Джарвиса", "Новая версия ставится сама, Джарвис перезапускается за 20 секунд"],
    ["auto_official", "Официальные плагины", "Погода, музыка, умный дом и другие плагины YaJarvis"],
    ["auto_community", "Плагины сообщества", "Плагины других авторов — из их репозиториев на GitHub"],
  ];
  let releasesUrl = $derived(
    update?.repo ? `https://github.com/${update.repo}/releases` : "https://github.com/newfpv/YaJarvis/releases"
  );
  let releaseUrl = $derived(
    update?.repo && update?.latest ? `https://github.com/${update.repo}/releases/tag/v${update.latest}` : releasesUrl
  );
  let cleanNotes = $derived(stripLeadingTitle(update?.notes, update?.latest));

  onMount(() => {
    void load().then(() => {
      try {
        const saved = JSON.parse(sessionStorage.getItem(intentKey) || "null");
        if (saved && ["install", "rollback"].includes(saved.operation) && typeof saved.release === "string" && typeof saved.transaction === "string" && typeof saved.started === "number") {
          familyIntent = saved;
          void monitorFamily();
        }
      } catch { /* Ignore incomplete browser state. */ }
    });
    return () => controller.abort();
  });

  function stripLeadingTitle(raw, latest) {
    const text = String(raw ?? "").trim();
    if (!text) return "";
    const lines = text.split(/\r?\n/);
    const first = lines[0]?.trim() || "";
    const ver = String(latest ?? "").trim().replace(/^v/i, "");
    if (/^#{1,3}\s+/.test(first) && ver && first.toLowerCase().includes(ver.toLowerCase())) {
      return lines.slice(1).join("\n").trim();
    }
    return text;
  }

  async function load() {
    try {
      update = await api("GET", "/api/update", undefined, { signal });
    } catch (error) {
      if (!signal.aborted) loadError = error.message;
    }
  }

  async function run(operation, action) {
    if (pending) return;
    pending = operation;
    try {
      await action();
    } catch (error) {
      if (!signal.aborted) toast(error.message, true);
    } finally {
      pending = "";
    }
  }

  function savePreferences(changes, message) {
    void run("preferences", async () => {
      await api("PUT", "/api/update", changes);
      if (signal.aborted) return;
      update = { ...update, ...changes };
      toast(message);
    });
  }

  function setAuto(key, title, on) {
    // Без проверки нечего ставить: включая автообновление, включаем и проверку.
    savePreferences(on ? { [key]: on, check: true } : { [key]: on }, `${title}: ${on ? "обновляются сами" : "вручную"}`);
  }

  function setCheck(on) {
    savePreferences({ check: on }, on ? "Буду сообщать о новых версиях" : "Проверка обновлений выключена");
  }

  function setStats(stats) {
    savePreferences({ stats }, stats ? "Счётчик включён" : "Счётчик выключен");
  }

  function checkNow() {
    if (familyIntent && !monitoring) {
      rememberIntent({ ...familyIntent, started: Date.now() });
      void monitorFamily();
    }
    void run("check", async () => {
      const next = await api("POST", "/api/update/check");
      if (!signal.aborted) update = next;
    });
  }

  function install() {
    void run("install", async () => {
      if (update.stable?.enabled) { await startFamily("install"); return; }
      await api("POST", "/api/update/install");
      await waitRestart("Обновление скачано — Джарвис перезапускается");
    });
  }

  function rollback() {
    void run("rollback", async () => {
      await startFamily("rollback");
    });
  }

  function installFile(event) {
    const input = event.currentTarget;
    const file = input.files[0];
    input.value = "";
    if (!file) return;
    void run("upload", async () => {
      toast("Загружаю на колонку…");
      await upload("PUT", "/api/update/upload", file);
      await waitRestart("Файл принят — Джарвис перезапускается");
    });
  }
</script>

<div class="updates">
  {#if loadError}
    <p class="err" role="alert">{loadError}</p>
  {:else if update}
    {#if update.stable?.enabled}
      <section class="sec">
        <div class="sec-h"><h2>Семейный Stable</h2><p>Проверенные выпуски устанавливаются ночью с 3 до 6. Кнопка обновления запускает установку в другое время, когда колонка свободна.</p></div>
        <div class="sec-b">
          <p>Выпуск {update.stable.state?.installed_release_id ?? "—"} · {update.stable.transaction?.phase ?? "ожидание первого выпуска"}</p>
          {#if update.stable.transaction?.phase === "probation"}<p role="status">Идёт проверка стабильности. Выпуск ещё не подтверждён.</p>{/if}
          {#if confirmation}<p id="stable-confirmation" role="status" class:err={confirmationError}>{confirmation}</p>{/if}
          {#if !update.stable.config_valid}<p class="err">Проверьте локальную конфигурацию Stable.</p>{/if}
          {#if !update.stable.supervisor_ready}<p class="err">Для обновления требуется семейный supervisor.</p>{/if}
          {#if update.stable.state?.error}<p class="err">{update.stable.state.error}</p>{/if}
          {#if update.stable.error}<p class="err">{update.stable.error}</p>{/if}
          {#if update.stable.state?.quarantined?.length}<p>Изолированные выпуски {update.stable.state.quarantined.join(", ")}</p>{/if}
          <button class="btn" type="button" disabled={!!pending || !update.stable.can_rollback} onclick={rollback}>Вернуть предыдущий комплект</button>
          <small>Ядро, плагины и сохранённые настройки восстанавливаются вместе. Отвергнутый выпуск повторно не устанавливается.</small>
        </div>
      </section>
    {/if}
    <section class="sec">
      <div class="sec-h"><h2>Версия Джарвиса</h2><p>Прошивка колонки, ручное обновление и проверка релизов</p></div>
      <div class="sec-b">
        <div class="f">
          <label for="upd-check">Текущая версия</label>
          <span class="ctl upd-ctl">
            <button id="upd-check" class="btn" type="button" disabled={!!pending} onclick={checkNow}>
              {@html icon("refresh")}
              {pending === "check" ? "Проверяю…" : "Проверить"}
            </button>
            {#if !update.stable?.enabled}
            <label class={["btn ghost upd-file", styles.file]} data-tip={`Поставить файл ${update.asset} с компьютера`}>
              {@html icon("upload")}
              Файлом…
              <input type="file" disabled={!!pending || !!update.stable?.enabled} onchange={installFile}>
            </label>
            <a class="btn ghost" href={releasesUrl} target="_blank" rel="noopener noreferrer" data-tip="Все релизы на GitHub">
              GitHub {@html icon("ext")}
            </a>
            {/if}
          </span>
          <small class="upd-ver">
            <strong class="mono">{update.version}</strong>
            {#if update.busy}
              <span class={[styles.pill, styles.pillBusy]}><span class="spin"></span>{update.busy}…</span>
            {:else if update.available}
              <span class={[styles.pill, styles.pillAccent]}>Доступна {update.latest}</span>
            {:else if update.latest}
              <span class={[styles.pill, styles.pillOk]}>Актуальная</span>
            {/if}
            {#if update.checked}<span>· проверено {update.checked}</span>{/if}
          </small>
          {#if !update.stable?.enabled}<small>Через «Файлом…» можно установить новую сборку или откатиться на прошлую версию (скачайте <span class="mono">{update.asset}</span> из релизов GitHub).</small>{/if}
        </div>

        {#if update.error}
          <p class="err" role="alert">{update.error}</p>
        {/if}

        {#if update.available}
          <div class="f">
            <label for="upd-install">Доступна версия {update.latest}{#if update.stable?.enabled} · выпуск {update.release_id}{/if}</label>
            <button id="upd-install" class="btn primary" type="button" disabled={!!pending || !!familyIntent} onclick={install}>
              {pending === "install" ? "Скачиваю…" : update.stable?.enabled ? "Обновить сейчас" : `Обновить до ${update.latest}`}
            </button>
            {#if !update.stable?.enabled}<small>Обновление по воздуху · <a href={releaseUrl} target="_blank" rel="noopener noreferrer">Страница релиза ↗</a></small>{/if}
          </div>
        {/if}

        {#if cleanNotes}
          <div class="f upd-notes-row">
            <span class="lbl">Что нового{update.latest ? ` в ${update.latest}` : ""}</span>
            <div class={styles.notes}>{@html renderMarkdown(cleanNotes)}</div>
          </div>
        {/if}
      </div>
    </section>

    <section class="sec">
      <div class="sec-h"><h2>Автообновление</h2><p>Проверка расписания и ночная установка с 3 до 6 утра</p></div>
      <div class="sec-b">
        <div class="f">
          <label for="upd-notify">Сообщать о новых версиях</label>
          <SettingSelect id="upd-notify" label="Сообщать о новых версиях" value={!!update.check} disabled={!!pending || !!update.stable?.enabled}
            onchange={setCheck} />
          <small>{update.repo ? "Раз в 6 часов колонка смотрит GitHub и показывает на главной, что вышло." : "Укажите репозиторий обновлений или выберите файл с компьютера."}</small>
        </div>
        {#each AUTO as [key, title, hint] (key)}
          <div class="f">
            <label for={"upd-" + key}>{title}</label>
            <SettingSelect id={"upd-" + key} label={title} value={!!update.check && !!update[key]} disabled={!!pending || !!update.stable?.enabled}
              onchange={(on) => setAuto(key, title, on)} />
            <small>{hint}</small>
          </div>
        {/each}
        <div class="f">
          <label for="upd-stats">Счётчик установок</label>
          <SettingSelect id="upd-stats" label="Счётчик установок" value={update.stats} disabled={!!pending || !!update.stable?.enabled}
            onchange={setStats} />
          <small>При первом запуске и обновлении колонка один раз запрашивает пустой файл на GitHub по модели и версии — без IP-адресов, ключей и идентификаторов.</small>
        </div>
      </div>
    </section>
  {:else}
    <p class="note">Загружаю сведения об обновлениях…</p>
  {/if}
</div>

<style>
  .updates {display:grid;gap:0}
  .upd-ctl {width:auto !important;flex-wrap:wrap !important}
  .upd-ver {display:flex;align-items:center;gap:8px;flex-wrap:wrap}
  .upd-ver strong {color:var(--fg);font-size:13px}
  .upd-file {position:relative;cursor:pointer}
  .upd-notes-row {display:grid !important;gap:8px}
</style>
