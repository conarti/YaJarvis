local function cfg()
  local s = type(jarvis.settings) == "table" and jarvis.settings or {}
  local host = type(s.host) == "string" and s.host:match("^%s*(.-)%s*$") or ""
  if host == "" then host = "192.168.0.56" end
  local port = tonumber(s.port) or 8765
  port = math.floor(port)
  if port < 1 or port > 65535 then port = 8765 end
  local token = type(s.token) == "string" and s.token:match("^%s*(.-)%s*$") or ""
  local allow_control = s.allow_control ~= false
  return host, port, token, allow_control
end

local function allowed(ctx)
  return not (ctx and ctx.caller)
end

local function call_pc(method, route, payload, timeout_ms, raw_json_reply)
  local host, port, token = cfg()
  if token == "" then
    return nil, "Не задан токен доступа к ПК в настройках плагина."
  end
  local url = string.format("http://%s:%d%s", host, port, route)
  local headers = {
    ["Authorization"] = "Bearer " .. token,
    ["Accept"] = "application/json"
  }
  local opts = {
    method = method,
    headers = headers,
    timeout_ms = timeout_ms or 12000
  }
  if payload ~= nil then
    headers["Content-Type"] = "application/json"
    opts.body = jarvis.json.encode(payload)
  end
  local ok, res = pcall(jarvis.fetch, url, opts)
  if not ok or type(res) ~= "table" then
    jarvis.status("Нет связи с ПК")
    return nil, "Компьютер недоступен по локальной сети. Проверь, включён ли ПК."
  end
  if not res.ok then
    local parsed_ok, data = pcall(jarvis.json.decode, res.body or "")
    if parsed_ok and type(data) == "table" and type(data.error) == "string" then
      return nil, data.error
    end
    return nil, string.format("Сервис ПК вернул HTTP %s.", tostring(res.status))
  end
  jarvis.status("ПК на связи")
  if raw_json_reply then
    return res.body, nil
  end
  local parsed_ok, data = pcall(jarvis.json.decode, res.body or "")
  if not parsed_ok or type(data) ~= "table" then
    return nil, "Некорректный ответ сервиса ПК."
  end
  return data, nil
end

local function check_health()
  local data, err = call_pc("GET", "/health", nil, 4000, false)
  if err then return err end
  local win = type(data.active_window) == "string" and data.active_window ~= "" and data.active_window or "рабочий стол"
  local res_str = type(data.resolution) == "string" and (" (" .. data.resolution .. ")") or ""
  return "Компьютер на связи" .. res_str .. ". Активное окно: " .. win .. "."
end

local function command(text, ctx)
  if not allowed(ctx) or type(text) ~= "string" then return nil end
  text = jarvis.normalize(text)
  if text == "статус подключения компьютера" or text == "статус компьютера" or text == "проверь связь с компьютером" then
    return check_health()
  end
  return nil
end

local function panel_action(req)
  if type(req) == "table" and req.action == "ping" then
    return { message = check_health() }
  end
  return { message = "Неизвестное действие." }
end

return {
  init = function()
    jarvis.status("Готов к подключению к ПК")
  end,
  configure = function()
    jarvis.status("Настройки обновлены")
  end,
  command = command,
  panel_action = panel_action,
  tools = {
    {
      name = "inspect_pc_screen",
      description = "Сделать скриншот (снимок) экрана Windows-ПК ДЛЯ СЕБЯ, чтобы увидеть, что сейчас на мониторе или под курсором, и ответить хозяину голосом. Вызывай ИМЕННО inspect_pc_screen (а не отправку файла в Telegram!), когда хозяин сидит за ПК, обсуждает игру или окно и говорит «сделай скриншот», «посмотри на экран», «глянь, на что я навёлся». Для чтения предмета/камня/тултипа под курсором мыши в игре используй scope=\"cursor\" (быстрый чёткий кроп 1:1 вокруг курсора). Для осмотра неактивного окна без выхода из игры укажи window_title. Для чтения сайтов, гайдов и трейда используй инструмент web_browser.",
      parameters = {
        type = "object",
        properties = {
          scope = {
            type = "string",
            enum = {"monitor", "window", "cursor"},
            description = "monitor - весь монитор (по умолчанию), window - только активное окно, cursor - быстрый детальный квадрат 960x960 1:1 вокруг курсора мыши (лучший выбор для тултипов в играх)"
          },
          window_title = {
            type = "string",
            description = "Опционально: часть заголовка фонового окна на ПК, чтобы снять его через PrintWindow без переключения фокуса из активной игры"
          }
        }
      },
      handler = function(args, ctx)
        if not allowed(ctx) then return "Доступ из других плагинов запрещён." end
        local raw_scope = type(args) == "table" and type(args.scope) == "string" and args.scope or "monitor"
        local scope = (raw_scope == "window" or raw_scope == "cursor") and raw_scope or "monitor"
        local window_title = type(args) == "table" and type(args.window_title) == "string" and args.window_title or ""
        local raw, err = call_pc("POST", "/screen", { scope = scope, window_title = window_title }, 12000, true)
        if err then return err end
        return raw
      end
    },
    {
      name = "quick_pc_action",
      description = "Быстрые системные команды на Windows-ПК без снятия скриншота: wait_online (подождать до 45 сек появления ПК в сети сразу после Wake-on-LAN), переключение/сворачивание/разворачивание/закрытие окон, список окон, открытие программ и URL, управление медиа и громкостью, блокировка/сон/гибернация/выключение ПК. После вызова wake_pc_wol вызывай quick_pc_action с action=\"wait_online\", чтобы дождаться загрузки ПК перед скриншотами или действиями. Опасные операции (sleep, hibernate, shutdown, restart) запрещено вызывать с confirmed=true без предварительного согласия пользователя.",
      parameters = {
        type = "object",
        properties = {
          action = {
            type = "string",
            enum = {
              "wait_online",
              "list_windows",
              "focus_window",
              "minimize_window",
              "maximize_window",
              "close_window",
              "open_target",
              "media",
              "power"
            },
            description = "Тип быстрой команды"
          },
          target = {
            type = "string",
            description = "Для wait_online: сколько секунд ждать появления ПК в сети (по умолчанию 45). Для окон: часть заголовка или имени процесса (пусто - текущее окно). Для open_target: URL (https://...) или название программы (taskmgr.exe, calc.exe и т.д.). Для media: play_pause, next, prev, mute, vol_up, vol_down. Для power: lock, sleep, hibernate, shutdown, restart."
          },
          confirmed = {
            type = "boolean",
            description = "Передавай true ТОЛЬКО после того, как пользователь подтвердил опасное действие в ответ на твой вопрос."
          }
        },
        required = {"action"}
      },
      handler = function(args, ctx)
        if not allowed(ctx) then return "Доступ из других плагинов запрещён." end
        if type(args) ~= "table" or type(args.action) ~= "string" then
          return "Укажи действие."
        end
        if args.action == "wait_online" then
          local max_wait = tonumber(args.target) or 45
          if max_wait < 5 then max_wait = 5 end
          if max_wait > 55 then max_wait = 55 end
          local attempts = math.max(1, math.floor(max_wait / 3))
          for i = 1, attempts do
            local data, err = call_pc("GET", "/health", nil, 3000, false)
            if not err and type(data) == "table" and data.ok then
              local win = type(data.active_window) == "string" and data.active_window ~= "" and data.active_window or "рабочий стол"
              return "Компьютер вышел на связь. Активное окно: " .. win .. "."
            end
          end
          return "Компьютер пока не ответил по локальной сети за " .. tostring(max_wait) .. " сек. Возможно, он не проснулся от Wake-on-LAN или Windows ждёт ввода пароля на экране входа."
        end
        local _, _, _, allow_control = cfg()
        if not allow_control and args.action ~= "list_windows" then
          return "Управление компьютером выключено в настройках плагина."
        end
        local data, err = call_pc("POST", "/quick", {
          action = args.action,
          target = type(args.target) == "string" and args.target or "",
          confirmed = args.confirmed == true
        }, 12000, false)
        if err then return err end
        return type(data.result) == "string" and data.result or "Выполнено."
      end
    },
    {
      name = "pc_ui_action",
      description = "Выполняет одно действие или цепочку steps мыши/клавиатуры в интерфейсе Windows (click, double_click, right_click, move, drag, scroll, type_text, press_key, wait) и возвращает обновлённый снимок экрана. Если кликаешь по координатам x и y (0..1000), НЕ передавай element_id (или передай 0). Деструктивные клики (удаление, оплата, сброс, отправка заказа) вызывай с confirmed=true только после устного подтверждения пользователя.",
      parameters = {
        type = "object",
        properties = {
          action = {
            type = "string",
            enum = {"click", "double_click", "right_click", "move", "drag", "scroll", "type_text", "press_key", "wait"},
            description = "Действие в интерфейсе"
          },
          element_id = {
            type = "integer",
            description = "Номер элемента [N] из последнего дерева inspect_pc_screen / pc_ui_action"
          },
          x = {
            type = "number",
            description = "Горизонтальная координата 0..1000 на последнем снимке"
          },
          y = {
            type = "number",
            description = "Вертикальная координата 0..1000 на последнем снимке"
          },
          to_x = {
            type = "number",
            description = "Конечная координата X (0..1000) для drag"
          },
          to_y = {
            type = "number",
            description = "Конечная координата Y (0..1000) для drag"
          },
          text = {
            type = "string",
            description = "Текст для ввода при action=type_text"
          },
          press_enter = {
            type = "boolean",
            description = "Нажать Enter после type_text"
          },
          key = {
            type = "string",
            description = "Клавиша или сочетание для action=press_key, например Enter, Escape, Space, Tab, F5, Ctrl+L, Ctrl+T, Ctrl+W, Alt+Left, Win+D"
          },
          scroll_delta = {
            type = "integer",
            description = "Количество шагов колеса мыши для scroll: положительное число - вниз, отрицательное - вверх (например 5 или -5)"
          },
          wait_sec = {
            type = "number",
            description = "Длительность ожидания в секундах (0.5..15, по умолчанию 1.5) для action=wait"
          },
          confirmed = {
            type = "boolean",
            description = "Передавай true ТОЛЬКО после устного согласия пользователя на опасное действие."
          },
          steps = {
            type = "array",
            description = "Опционально: пакет до 8 последовательных действий за один вызов (каждый элемент - объект с полями action, element_id, x, y, text, press_enter, key, wait_sec)",
            items = {
              type = "object",
              properties = {
                action = { type = "string" },
                element_id = { type = "integer" },
                x = { type = "number" },
                y = { type = "number" },
                text = { type = "string" },
                press_enter = { type = "boolean" },
                key = { type = "string" },
                scroll_delta = { type = "integer" },
                wait_sec = { type = "number" }
              }
            }
          }
        },
        required = {"action"}
      },
      handler = function(args, ctx)
        if not allowed(ctx) then return "Доступ из других плагинов запрещён." end
        local _, _, _, allow_control = cfg()
        if not allow_control then
          return "Управление компьютером выключено в настройках плагина."
        end
        if type(args) ~= "table" or type(args.action) ~= "string" then
          return "Укажи действие."
        end
        local raw, err = call_pc("POST", "/ui", args, 25000, true)
        if err then return err end
        return raw
      end
    }
  }
}
