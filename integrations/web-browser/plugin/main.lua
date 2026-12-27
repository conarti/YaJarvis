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

local function call_server(method, route, payload, timeout_ms, raw_reply)
  local host, port, token = cfg()
  if token == "" then
    return nil, "Не задан токен серверного браузера в настройках плагина."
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
    jarvis.status("Сервер браузера недоступен")
    return nil, "Не удалось связаться с серверным браузером."
  end
  if not res.ok then
    local pok, data = pcall(jarvis.json.decode, res.body or "")
    if pok and type(data) == "table" and type(data.error) == "string" then
      return nil, data.error
    end
    return nil, "Серверный браузер вернул HTTP " .. tostring(res.status)
  end
  jarvis.status("Браузер готов")
  if raw_reply then
    return res.body, nil
  end
  local pok, data = pcall(jarvis.json.decode, res.body or "")
  if not pok or type(data) ~= "table" then
    return nil, "Некорректный JSON от серверного браузера."
  end
  return data, nil
end

local function fallback_station_reader(target_url)
  if target_url == "" then
    return "Серверный браузер недоступен и URL не указан."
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
    return "Серверный браузер временно недоступен, резервное чтение страницы тоже не удалось."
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

  if (not cookies or #cookies == 0) and pc_token ~= "" then
    local pc_url = string.format("http://%s:%d/cookies/export", pc_host, pc_port)
    local ok, res = pcall(jarvis.fetch, pc_url, {
      method = "POST",
      headers = {
        ["Authorization"] = "Bearer " .. pc_token,
        ["Content-Type"] = "application/json"
      },
      body = jarvis.json.encode({ domain = domain_filter or "" }),
      timeout_ms = 12000
    })
    if ok and type(res) == "table" and res.ok then
      local pok, data = pcall(jarvis.json.decode, res.body or "")
      if pok and type(data) == "table" and type(data.cookies) == "table" and #data.cookies > 0 then
        cookies = data.cookies
        source_label = tostring(data.browser or "ПК")
      elseif pok and type(data) == "table" and type(data.hint) == "string" then
        return data.hint
      end
    end
  end

  if not cookies or #cookies == 0 then
    return "Нет подготовленных кук для импорта. Вставьте JSON кук (например из расширения Cookie-Editor) в настройки плагина «Веб-браузер Джарвиса» или сохраните их в %LOCALAPPDATA%\\YaJarvis-PC\\cookies.json на ПК."
  end

  local data, err = call_server("POST", "/cookies", { cookies = cookies }, 25000, false)
  if err then return "Ошибка загрузки кук на сервер: " .. err end
  return string.format("Готово: загружено %d кук из %s в постоянный профиль серверного браузера.", tonumber(data.imported) or #cookies, source_label)
end

local function open_url_on_pc(target_url)
  local _, _, _, pc_host, pc_port, pc_token = cfg()
  if pc_token == "" then
    return "Не задан токен сервиса ПК в настройках плагина веб-браузера."
  end
  if target_url == "" then
    local cur, err = call_server("POST", "/browser", { action = "current_url" }, 10000, false)
    if err then return err end
    target_url = type(cur.url) == "string" and cur.url or ""
  end
  if target_url == "" or target_url == "about:blank" then
    return "В серверном браузере сейчас нет открытой страницы."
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
  return "Открыл страницу " .. target_url .. " на экране компьютера."
end

local function check_health()
  local data, err = call_server("GET", "/health", nil, 6000, false)
  if err then return err end
  local state = data.browser_running and "сессия активна" or "готов к запуску по первому запросу"
  return "Серверный браузер на связи (" .. state .. ")."
end

return {
  init = function()
    jarvis.status("Готов")
  end,
  configure = function()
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
      description = "Собственный быстрый браузер Джарвиса на выделенном сервере (playwright-cli). Работает 24/7 независимо от компьютера хозяина и не трогает его экран и мышь. ВСЕГДА используй web_browser вместо браузера на ПК, когда нужно открыть сайт, гайд, трейд, документацию, форум, проверить стрим/статус онлайн, покликать вкладки, заполнить фильтры или прочитать страницу. По умолчанию возвращает удобное текстовое ARIA-дерево элементов с метками ref (e1, e2, e15...) - используй их для мгновенных кликов (action=\"click\", ref=\"e15\"), ввода (action=\"fill\", ref=\"e5\", text=\"...\") и поиска по тексту страницы (action=\"find\", find_text=\"...\"). Скриншот (screenshot=true) запрашивай только если нужно рассмотреть картинку или визуальную схему.",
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
              "eval",
              "sync_cookies",
              "open_on_pc",
              "close"
            },
            description = "Команда браузера: open (открыть url), find (найти фрагмент текста на странице без чтения всего дерева), click/hover/fill/select (по ref вроде e15 из ARIA-снапшота), scroll (прокрутка), sync_cookies (подтянуть куки), open_on_pc (показать текущую или указанную ссылку на мониторе ПК хозяина)."
          },
          url = {
            type = "string",
            description = "Адрес страницы для open / open_on_pc (или фильтр домена для sync_cookies)"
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
            description = "Фильтр текста: возвращает только узлы снапшота вокруг нужного слова/названия (очень удобно на больших страницах и гайдах)"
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
            description = "Прокрутка в пикселях для scroll: положительное число - вниз (например 800), отрицательное - вверх (-800)"
          },
          tab_index = {
            type = "integer",
            description = "Индекс вкладки (0, 1, 2...) для switch_tab / close_tab"
          },
          new_tab = {
            type = "boolean",
            description = "Открыть url в новой вкладке при action=open"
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
        local raw, err = call_server("POST", "/browser", args, 40000, true)
        if err then
          if args.action == "open" and type(args.url) == "string" and args.url ~= "" then
            return fallback_station_reader(args.url)
          end
          return err
        end
        return raw
      end
    }
  }
}
