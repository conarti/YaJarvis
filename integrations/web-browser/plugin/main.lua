local active_backend = "auto"
local pc_probe_online = nil
local pc_probe_at = 0

local function trim(s)
  return type(s) == "string" and s:match("^%s*(.-)%s*$") or ""
end

local function cfg()
  local s = type(jarvis.settings) == "table" and jarvis.settings or {}
  local host = trim(s.server_host)
  if host == "" then host = "46.36.223.184" end
  local port = math.floor(tonumber(s.server_port) or 8790)
  if port < 1 or port > 65535 then port = 8790 end
  local token = trim(s.server_token)
  local pc_host = trim(s.pc_host)
  if pc_host == "" then pc_host = "192.168.0.56" end
  local pc_port = math.floor(tonumber(s.pc_port) or 8765)
  local pc_token = trim(s.pc_token)
  local cookies_json = trim(s.cookies_json)
  return host, port, token, pc_host, pc_port, pc_token, cookies_json
end

local function allowed(ctx)
  return not (ctx and ctx.caller)
end

local function call_endpoint(host, port, token, label, method, route, payload, timeout_ms, raw_reply)
  if token == "" then
    return nil, "Не задан токен для " .. label .. " в настройках плагина.", false
  end
  local url = string.format("http://%s:%d%s", host, port, route)
  local headers = {
    ["Authorization"] = "Bearer " .. token,
    ["Accept"] = "application/json"
  }
  local opts = {
    method = method,
    headers = headers,
    timeout_ms = timeout_ms or 35000
  }
  if payload ~= nil then
    headers["Content-Type"] = "application/json"
    opts.body = jarvis.json.encode(payload)
  end
  local ok, res = pcall(jarvis.fetch, url, opts)
  if not ok or type(res) ~= "table" then
    return nil, "Не удалось связаться с " .. label .. ".", true
  end
  if not res.ok then
    local pok, data = pcall(jarvis.json.decode, res.body or "")
    if pok and type(data) == "table" and type(data.error) == "string" then
      return nil, data.error, false
    end
    return nil, label .. " вернул HTTP " .. tostring(res.status), false
  end
  if raw_reply then
    return res.body, nil, false
  end
  local pok, data = pcall(jarvis.json.decode, res.body or "")
  if not pok or type(data) ~= "table" then
    return nil, "Некорректный JSON от " .. label .. ".", false
  end
  return data, nil, false
end

local function call_server(method, route, payload, timeout_ms, raw_reply)
  local host, port, token = cfg()
  return call_endpoint(host, port, token, "серверного браузера", method, route, payload, timeout_ms, raw_reply)
end

local function call_pc_browser(method, route, payload, timeout_ms, raw_reply)
  local _, _, _, pc_host, pc_port, pc_token = cfg()
  return call_endpoint(pc_host, pc_port, pc_token, "браузера на ПК", method, route, payload, timeout_ms, raw_reply)
end

local function is_pc_online(force)
  local _, _, _, pc_host, pc_port, pc_token = cfg()
  if pc_token == "" then return false end
  local now = jarvis.now()
  if not force and pc_probe_online ~= nil and (now - pc_probe_at) < 15000 then
    return pc_probe_online
  end
  local data, err = call_endpoint(pc_host, pc_port, pc_token, "ПК", "GET", "/health", nil, 900, false)
  pc_probe_online = (not err and type(data) == "table" and data.ok == true)
  pc_probe_at = now
  return pc_probe_online
end

local function fallback_station_reader(target_url)
  if target_url == "" then
    return "Браузер недоступен и URL не указан."
  end
  if not target_url:match("^https?://") then
    target_url = "https://" .. target_url
  end
  local reader_url = "https://r.jina.ai/" .. target_url
  local ok, res = pcall(jarvis.fetch, reader_url, {
    method = "GET",
    headers = { ["X-Return-Format"] = "markdown" },
    timeout_ms = 20000
  })
  if not ok or type(res) ~= "table" or not res.ok then
    return "Серверный браузер и ПК сейчас недоступны, резервное чтение страницы тоже не удалось."
  end
  local body = tostring(res.body or "")
  if #body > 8000 then
    body = body:sub(1, 8000) .. "\n... [обрезано до 8000 байт]"
  end
  return "(Резервное чтение напрямую с колонки)\n" .. body
end

local function normalize_cookie_list(parsed)
  local list = type(parsed) == "table" and (parsed.cookies or parsed) or nil
  if type(list) ~= "table" then return nil end
  local out = {}
  local map_ss = {
    no_restriction = "None",
    unspecified = "Lax",
    lax = "Lax",
    strict = "Strict",
    none = "None"
  }
  for _, c in ipairs(list) do
    if type(c) == "table" and type(c.name) == "string" and type(c.domain) == "string" then
      local secure = c.secure == true
      local ss = map_ss[tostring(c.sameSite or "lax"):lower()] or "Lax"
      if ss == "None" and not secure then ss = "Lax" end
      local exp = tonumber(c.expires or c.expirationDate) or -1
      table.insert(out, {
        name = c.name,
        value = tostring(c.value or ""),
        domain = c.domain,
        path = type(c.path) == "string" and c.path ~= "" and c.path or "/",
        expires = exp,
        httpOnly = c.httpOnly == true,
        secure = secure,
        sameSite = ss
      })
    end
  end
  return out
end

local function sync_cookies_flow(domain_filter)
  local _, _, _, pc_host, pc_port, pc_token, cookies_json = cfg()
  local cookies = nil
  local source_label = ""

  if cookies_json ~= "" then
    local pok, parsed = pcall(jarvis.json.decode, cookies_json)
    if pok then
      cookies = normalize_cookie_list(parsed)
      source_label = "настроек панели"
    end
  end

  if (not cookies or #cookies == 0) and pc_token ~= "" and is_pc_online(false) then
    local pc_url = string.format("http://%s:%d/cookies/export", pc_host, pc_port)
    local ok, res = pcall(jarvis.fetch, pc_url, {
      method = "POST",
      headers = {
        ["Authorization"] = "Bearer " .. pc_token,
        ["Content-Type"] = "application/json"
      },
      body = jarvis.json.encode({ domain = domain_filter or "" }),
      timeout_ms = 10000
    })
    if ok and type(res) == "table" and res.ok then
      local pok, data = pcall(jarvis.json.decode, res.body or "")
      if pok and type(data) == "table" and type(data.cookies) == "table" and #data.cookies > 0 then
        cookies = data.cookies
        source_label = tostring(data.browser or "ПК")
      end
    end
  end

  if not cookies or #cookies == 0 then
    return "Нет подготовленного JSON кук. Пока ПК включён, браузер работает напрямую через твою живую сессию Helium без переноса кук."
  end

  local imported_targets = {}
  local data, err = call_server("POST", "/cookies", { cookies = cookies }, 25000, false)
  if not err and data then
    table.insert(imported_targets, "серверный браузер")
  end
  if pc_token ~= "" and is_pc_online(false) then
    local pc_data, pc_err = call_pc_browser("POST", "/browser/cookies", { cookies = cookies }, 25000, false)
    if not pc_err and pc_data then
      table.insert(imported_targets, "браузер на ПК")
    end
  end
  if #imported_targets == 0 then
    return "Ошибка загрузки кук: " .. tostring(err or "нет доступных браузеров")
  end
  return string.format("Готово: загружено %d кук из %s в %s.", #cookies, source_label, table.concat(imported_targets, " и "))
end

local function open_url_on_pc(target_url)
  local _, _, _, pc_host, pc_port, pc_token = cfg()
  if pc_token == "" then
    return "Не задан токен сервиса ПК в настройках плагина веб-браузера."
  end
  if target_url == "" then
    local cur, err
    if active_backend == "pc" or is_pc_online(false) then
      cur, err = call_pc_browser("POST", "/browser", { action = "current_url" }, 10000, false)
    else
      cur, err = call_server("POST", "/browser", { action = "current_url" }, 10000, false)
    end
    if err then return err end
    target_url = type(cur.url) == "string" and cur.url or ""
  end
  if target_url == "" or target_url == "about:blank" then
    return "Сейчас нет открытой страницы для вывода на экран."
  end
  local pc_url = string.format("http://%s:%d/quick", pc_host, pc_port)
  local ok, res = pcall(jarvis.fetch, pc_url, {
    method = "POST",
    headers = {
      ["Authorization"] = "Bearer " .. pc_token,
      ["Content-Type"] = "application/json"
    },
    body = jarvis.json.encode({ action = "open_target", target = target_url }),
    timeout_ms = 8000
  })
  if not ok or type(res) ~= "table" or not res.ok then
    return "Не удалось открыть ссылку на ПК (проверь, включён ли компьютер)."
  end
  return "Открыл страницу " .. target_url .. " в видимом окне на экране компьютера."
end

local function check_health()
  local parts = {}
  if is_pc_online(true) then
    table.insert(parts, "Домашний ПК (Helium): активен (основной)")
  else
    table.insert(parts, "Домашний ПК: выключен")
  end
  local data, err = call_server("GET", "/health", nil, 6000, false)
  if err then
    table.insert(parts, "Сервер 24/7: недоступен (" .. err .. ")")
  else
    local st = data.browser_running and "активен" or "готов"
    table.insert(parts, "Сервер 24/7 (Xvfb): " .. st)
  end
  return table.concat(parts, " · ")
end

local function execute_browser_action(args)
  local _, _, _, _, _, pc_token = cfg()
  local prefer = type(args.backend) == "string" and args.backend or "auto"

  if args.action == "login_on_pc" then
    if pc_token == "" or not is_pc_online(true) then
      return "Компьютер сейчас выключен или недоступен по локальной сети."
    end
    local raw, err = call_pc_browser("POST", "/browser", {
      action = "login_window",
      url = type(args.url) == "string" and args.url or ""
    }, 35000, true)
    if err then return err end
    active_backend = "pc"
    return raw
  end

  -- Корневой приоритет: пока домашний ПК включён (и явно не запрошен только сервер),
  -- ведём всю сессию в одном месте - в живом Helium хозяина на домашнем IP без распыления вкладок.
  if prefer ~= "server" and pc_token ~= "" and is_pc_online(false) then
    local pc_raw, pc_err, net_fail = call_pc_browser("POST", "/browser", args, 55000, true)
    if not pc_err then
      active_backend = "pc"
      jarvis.status("Браузер (Helium на ПК)")
      return pc_raw
    end
    if net_fail then
      pc_probe_online = false
      pc_probe_at = jarvis.now()
    elseif prefer == "pc" then
      return pc_err
    end
  elseif prefer == "pc" then
    return "Домашний компьютер сейчас выключен. Оставь backend=\"auto\", чтобы выполнить запрос через серверный браузер 24/7."
  end

  -- Когда ПК выключен (или явно выбран backend="server") - работаем в полноценном Xvfb-браузере на сервере 24/7
  local raw, err = call_server("POST", "/browser", args, 45000, true)
  if not err then
    active_backend = "server"
    jarvis.status("Браузер (сервер 24/7)")
    return raw
  end

  if args.action == "open" and type(args.url) == "string" and args.url ~= "" then
    return fallback_station_reader(args.url)
  end
  return err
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
    if type(req) == "table" and (req.action == "sync-cookies" or req.action == "sync_cookies") then
      return { message = sync_cookies_flow("") }
    end
    return { message = "Неизвестное действие." }
  end,
  tools = {
    {
      name = "web_browser",
      description = "Собственный быстрый браузер ассистента на базе playwright-cli. Когда домашний ПК включён - автоматически работает в фоновой группе вкладок основного браузера Helium хозяина (домашний IP и все живые авторизации на Ozon, PoE2 Trade, Mobalytics, YouTube, Twitch), не трогая мышь и не сворачивая игру. Когда ПК выключен - автоматически работает через круглосуточный Xvfb-браузер на выделенном сервере. Возвращает текстовое ARIA-дерево элементов с метками ref (e1, e2, e15...) для кликов (action=\"click\", ref=\"e15\"), ввода (action=\"fill\") и поиска по странице (action=\"find\", find_text=\"...\"). ВАЖНО: 1) фоновые вкладки не видны поверх игры - если хозяин просит именно открыть/показать страницу или поиск ЕМУ на экране, вызови action=\"open_on_pc\"; если просто читал данные сам - не говори, что вкладка открыта перед глазами; 2) чтобы быстро закрыть все открытые тобой вкладки сайта за один шаг, вызывай action=\"close_tabs\" с подстрокой домена в url (например url=\"ozon.ru\").",
      parameters = {
        type = "object",
        properties = {
          action = {
            type = "string",
            enum = {
              "open",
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
              "sync_cookies",
              "login_on_pc",
              "open_on_pc",
              "close"
            },
            description = "Команда браузера: open (открыть url), find (найти фрагмент текста на странице), click/hover/fill/select (по ref вроде e15 из ARIA-снапшота), scroll (прокрутка), close_tabs (закрыть сразу все вкладки, чей URL или заголовок содержит подстроку из url/find_text), open_on_pc (вывести текущую или указанную страницу в видимое окно на мониторе ПК)."
          },
          url = {
            type = "string",
            description = "Адрес страницы для open / open_on_pc, либо подстрока домена/заголовка для пакетного закрытия close_tabs (например ozon.ru)"
          },
          ref = {
            type = "string",
            description = "Метка элемента из ARIA-снапшота (например e12) или селектор для click, fill, select, hover, snapshot"
          },
          text = {
            type = "string",
            description = "Текст для ввода (fill), выбора опции (select), поиска (find) или JS-выражения (eval)"
          },
          find_text = {
            type = "string",
            description = "Фильтр текста: возвращает только узлы снапшота вокруг нужного слова/названия (или фильтр для close_tabs)"
          },
          press_enter = {
            type = "boolean",
            description = "Отправить форму (Enter) сразу после fill"
          },
          key = {
            type = "string",
            description = "Клавиша для action=press (например Enter, Escape, ArrowDown)"
          },
          scroll_delta = {
            type = "integer",
            description = "Прокрутка в пикселях для scroll: положительное число - вниз (800), отрицательное - вверх (-800)"
          },
          tab_index = {
            type = "integer",
            description = "Индекс вкладки (0, 1, 2...) для switch_tab / close_tab / snapshot"
          },
          new_tab = {
            type = "boolean",
            description = "Открыть url в новой вкладке при action=open"
          },
          backend = {
            type = "string",
            enum = {"auto", "server", "pc"},
            description = "Оставь auto (по умолчанию): автоматически использует Helium на домашнем ПК, пока ПК включён, и сервер 24/7, когда ПК выключен"
          },
          screenshot = {
            type = "boolean",
            description = "Приложить JPEG-снимок страницы (по умолчанию false - читай быстрый ARIA-снапшот)"
          }
        },
        required = {"action"}
      },
      handler = function(args, ctx)
        if not allowed(ctx) then return "Доступ из других плагинов запрещён." end
        if type(args) ~= "table" or type(args.action) ~= "string" then
          return "Укажи action."
        end
        if args.action == "sync_cookies" then
          return sync_cookies_flow(type(args.url) == "string" and args.url or "")
        end
        if args.action == "open_on_pc" then
          return open_url_on_pc(type(args.url) == "string" and args.url or "")
        end
        return execute_browser_action(args)
      end
    }
  }
}
