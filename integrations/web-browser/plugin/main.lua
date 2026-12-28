local pc_probe_online = nil
local pc_probe_at = 0

local function trim(s)
  return type(s) == "string" and s:match("^%s*(.-)%s*$") or ""
end

local function cfg()
  local s = type(jarvis.settings) == "table" and jarvis.settings or {}
  local pc_host = trim(s.pc_host)
  if pc_host == "" then pc_host = "192.168.0.56" end
  local pc_port = math.floor(tonumber(s.pc_port) or 8765)
  if pc_port < 1 or pc_port > 65535 then pc_port = 8765 end
  local pc_token = trim(s.pc_token)
  return pc_host, pc_port, pc_token
end

local function allowed(ctx)
  return not (ctx and ctx.caller)
end

local function call_pc(method, route, payload, timeout_ms, raw_reply)
  local pc_host, pc_port, pc_token = cfg()
  if pc_token == "" then
    return nil, "Не задан токен сервиса ПК в настройках плагина веб-браузера.", false
  end
  local url = string.format("http://%s:%d%s", pc_host, pc_port, route)
  local headers = {
    ["Authorization"] = "Bearer " .. pc_token,
    ["Accept"] = "application/json"
  }
  --[[ Таймаут обязан быть меньше 25-секундного лимита инструмента в ядре, чтобы не вешать очередь Lua. ]]
  local opts = {
    method = method,
    headers = headers,
    timeout_ms = timeout_ms or 15000
  }
  if payload ~= nil then
    headers["Content-Type"] = "application/json"
    opts.body = jarvis.json.encode(payload)
  end
  local ok, res = pcall(jarvis.fetch, url, opts)
  if not ok or type(res) ~= "table" then
    return nil, "Не удалось связаться с сервисом на ПК.", true
  end
  if not res.ok then
    local pok, data = pcall(jarvis.json.decode, res.body or "")
    if pok and type(data) == "table" and type(data.error) == "string" then
      return nil, data.error, false
    end
    return nil, "Сервис ПК вернул HTTP " .. tostring(res.status), false
  end
  if raw_reply then
    return res.body, nil, false
  end
  local pok, data = pcall(jarvis.json.decode, res.body or "")
  if not pok or type(data) ~= "table" then
    return nil, "Некорректный JSON от сервиса ПК.", false
  end
  return data, nil, false
end

local function is_pc_online(force)
  local _, _, pc_token = cfg()
  if pc_token == "" then return false end
  local now = jarvis.now()
  if not force and pc_probe_online ~= nil and (now - pc_probe_at) < 12000 then
    return pc_probe_online
  end
  local data, err = call_pc("GET", "/health", nil, 1000, false)
  pc_probe_online = (not err and type(data) == "table" and data.ok == true)
  pc_probe_at = now
  return pc_probe_online
end

local function read_url_from_speaker(target_url, find_query)
  target_url = trim(target_url)
  if target_url == "" then
    return "Для чтения страницы укажи url."
  end
  if not target_url:match("^https?://") then
    target_url = "https://" .. target_url
  end
  local reader_url = "https://r.jina.ai/" .. target_url
  local ok, res = pcall(jarvis.fetch, reader_url, {
    method = "GET",
    headers = { ["X-Return-Format"] = "markdown" },
    timeout_ms = 10000
  })
  if not ok or type(res) ~= "table" or not res.ok then
    return "Не удалось прочитать страницу " .. target_url .. " напрямую с колонки."
  end
  local body = tostring(res.body or "")
  local q = trim(find_query):lower()
  if q ~= "" then
    local matched = {}
    local lines = {}
    for ln in body:gmatch("[^\r\n]+") do
      table.insert(lines, ln)
    end
    for i, ln in ipairs(lines) do
      if ln:lower():find(q, 1, true) then
        local lo = math.max(1, i - 3)
        local hi = math.min(#lines, i + 8)
        table.insert(matched, table.concat(lines, "\n", lo, hi))
        if #matched >= 8 then break end
      end
    end
    if #matched > 0 then
      body = table.concat(matched, "\n---\n")
    end
  end
  if #body > 8000 then
    body = body:sub(1, 8000) .. "\n... [обрезано до 8000 байт]"
  end
  jarvis.status("Чтение с колонки")
  return "(Чтение страницы напрямую с колонки)\n" .. body
end

local function open_url_on_pc(target_url)
  target_url = trim(target_url)
  if not is_pc_online(false) then
    return "Домашний компьютер сейчас выключен или недоступен."
  end
  if target_url == "" then
    local cur, err = call_pc("POST", "/browser", { action = "current_url" }, 7000, false)
    if err then return err end
    target_url = type(cur.url) == "string" and cur.url or ""
  end
  if target_url == "" or target_url == "about:blank" then
    return "Сейчас нет открытой страницы для вывода на экран."
  end
  local _, err = call_pc("POST", "/quick", { action = "open_target", target = target_url }, 7000, false)
  if err then return err end
  return "Открыл страницу " .. target_url .. " в видимом окне на экране компьютера."
end

local function check_health()
  if is_pc_online(true) then
    jarvis.status("ПК на связи (Helium)")
    return "Домашний ПК на связи: фоновые вкладки Helium доступны."
  end
  jarvis.status("Режим чтения с колонки")
  return "Домашний ПК выключен: доступно прямое чтение публичных страниц с колонки."
end

local function execute_browser_action(args)
  if args.action == "read" then
    return read_url_from_speaker(args.url, args.find_text or args.text)
  end

  if is_pc_online(false) then
    local payload = {}
    for k, v in pairs(args) do
      if k ~= "tab_index" or (type(v) == "number" and v >= 0) then
        payload[k] = v
      end
    end
    local raw, err, net_fail = call_pc("POST", "/browser", payload, 15000, true)
    if not err then
      jarvis.status("Браузер (Helium на ПК)")
      return raw
    end
    if net_fail then
      pc_probe_online = false
      pc_probe_at = jarvis.now()
    else
      return err
    end
  end

  if args.action == "open" and type(args.url) == "string" and trim(args.url) ~= "" then
    return read_url_from_speaker(args.url, args.find_text)
  end
  return "Домашний ПК сейчас выключен. Для чтения публичных страниц используй action=\"read\" с указанием url."
end

return {
  init = function()
    jarvis.status("Готов")
  end,
  configure = function()
    pc_probe_online = nil
    pc_probe_at = 0
    jarvis.status("Настройки обновлены")
  end,
  panel_action = function(req)
    if type(req) == "table" and req.action == "ping" then
      return { message = check_health() }
    end
    return { message = "Неизвестное действие." }
  end,
  tools = {
    {
      name = "web_browser",
      description = "Быстрый веб-браузер: пока домашний ПК включён, работает в фоновых вкладках браузера Helium хозяина (все живые авторизации на PoE2 Trade, Ozon, Mobalytics, YouTube, Twitch без перехвата мыши и игры); когда ПК выключен или нужно просто быстро прочитать статью по ссылке без открытия вкладок, используй action=\"read\". Для чтения видимого текста уже открытой вкладки на ПК используй action=\"text\" (с необязательным find_text) - это быстрее и надёжнее ручных JS-скриптов eval. Чтобы показать страницу хозяину на мониторе поверх окон, вызывай action=\"open_on_pc\". Чтобы закрыть открытые вкладки домена одним шагом, вызывай action=\"close_tabs\" с подстрокой в url.",
      parameters = {
        type = "object",
        properties = {
          action = {
            type = "string",
            enum = {
              "read",
              "open",
              "text",
              "snapshot",
              "find",
              "click",
              "dblclick",
              "hover",
              "fill",
              "select",
              "press",
              "scroll",
              "back",
              "reload",
              "tabs",
              "switch_tab",
              "close_tab",
              "close_tabs",
              "eval",
              "open_on_pc",
              "close"
            },
            description = "read - быстро прочитать текст любого публичного url напрямую с колонки без вкладок; open - открыть url в фоновой вкладке Helium на ПК; text - получить чистый видимый текст текущей вкладки Helium (с фильтром find_text); snapshot - ARIA-дерево элементов с метками ref (e12); find - поиск узлов в ARIA-дереве; click/fill/select/hover - действие по ref; tabs/switch_tab/close_tab/close_tabs - управление вкладками; open_on_pc - вывести страницу в видимое окно на мониторе ПК."
          },
          url = {
            type = "string",
            description = "Адрес страницы для read / open / open_on_pc или подстрока домена для close_tabs"
          },
          ref = {
            type = "string",
            description = "Метка элемента из ARIA-снапшота (например e12) для click, fill, select, hover"
          },
          text = {
            type = "string",
            description = "Текст для fill/select, поисковая строка для find/text или JS-выражение для eval"
          },
          find_text = {
            type = "string",
            description = "Фильтр подстроки для action=text, read, snapshot, find или close_tabs"
          },
          press_enter = {
            type = "boolean",
            description = "Нажать Enter сразу после fill"
          },
          key = {
            type = "string",
            description = "Клавиша для action=press (Enter, Escape, ArrowDown)"
          },
          scroll_delta = {
            type = "integer",
            description = "Прокрутка в пикселях для scroll (800 вниз, -800 вверх)"
          },
          tab_index = {
            type = "integer",
            description = "Индекс вкладки (0, 1, 2...) для switch_tab или close_tab; передавай -1, чтобы работать в текущей активной вкладке"
          },
          new_tab = {
            type = "boolean",
            description = "Открыть url в новой фоновой вкладке при action=open"
          },
          screenshot = {
            type = "boolean",
            description = "Приложить JPEG-снимок вкладки (по умолчанию false)"
          }
        },
        required = {"action"}
      },
      handler = function(args, ctx)
        if not allowed(ctx) then return "Доступ из других плагинов запрещён." end
        if type(args) ~= "table" or type(args.action) ~= "string" then
          return "Укажи action."
        end
        if args.action == "open_on_pc" then
          return open_url_on_pc(args.url)
        end
        return execute_browser_action(args)
      end
    }
  }
}
