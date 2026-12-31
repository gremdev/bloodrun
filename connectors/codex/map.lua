-- Protocol mapping for Codex app-server (JSON-RPC 2.0 over JSONL, without the
-- "jsonrpc" header on the wire). Pure Lua 5.1: no files, network, processes
-- or host modules. Made from the public docs and schema, not a recording.
-- map(line, ctx) returns event tables for the codex driver:
--   section 4: TextDelta, ThinkDelta, ToolStart, ToolArgs, ToolEnd, Usage, Done, Failed
--   driver:    Session { id }, Approval { id, ... }, ApprovalCancelled { id }, Reply { line }
-- Optional globals used by the shared jsonl state/approval layer:
--   prompt(text), cancel(), approval(request_id, allow, message).

local INIT_ID = "bloodrun-cx-init"
local THREAD_ID = "bloodrun-cx-thread"
local TURN_PREFIX = "bloodrun-cx-turn-"
local CANCEL_PREFIX = "bloodrun-cx-cancel-"

local thread_id = nil
local turn_id = nil
local turn_seq = 0
local cancel_seq = 0
local streamed_agent = {}
local streamed_think = {}
local open_tools = {}
local pending_approvals = {}
-- Threads of the helpers this agent started.
local helper_threads = {}

local function str_or_empty(v)
    if type(v) == "string" then return v end
    return ""
end

local function non_empty_str(v)
    local s = str_or_empty(v)
    if s ~= "" then return s end
    return nil
end

local function nonneg_num(v)
    if type(v) == "number" and v > 0 then return v end
    return 0
end

-- The grantRoot notice is reported to the driver as a dedicated
-- ApprovalDenied event (type, id, description), never inside model text,
-- so no model output can forge an approval-shaped event.

local function thread_in_scope(params)
    local tid = non_empty_str(params.threadId)
    if tid and thread_id and tid ~= thread_id then return false end
    return true
end

local function turn_in_scope(params)
    if not thread_in_scope(params) then return false end
    local tid = non_empty_str(params.turnId)
    if tid then
        if turn_id and tid ~= turn_id then return false end
    end
    return true
end

local function question_summary(params)
    local parts = {}
    if type(params.questions) == "table" then
        for _, q in ipairs(params.questions) do
            if type(q) == "table" then
                local header = non_empty_str(q.header)
                local question = non_empty_str(q.question)
                local text = question
                if header and question then
                    text = header .. ": " .. question
                elseif header then
                    text = header
                end
                if text then parts[#parts + 1] = text end
            end
        end
    end
    if #parts == 0 then
        return "Codex asked for input that Bloodrun cannot answer."
    end
    return "Codex asked for input that Bloodrun cannot answer: " .. table.concat(parts, "; ")
end

local function num_or_zero(v)
    if type(v) == "number" then return v end
    return 0
end

local function starts_with(s, prefix)
    return string.sub(s, 1, #prefix) == prefix
end

local function request_id_key(v)
    if type(v) == "number" then
        return "n:" .. string.format("%.0f", v)
    elseif type(v) == "string" then
        return "s:" .. v
    end
    return nil
end

local function raw_id_from_key(key)
    if starts_with(key, "n:") then
        return tonumber(string.sub(key, 3))
    elseif starts_with(key, "s:") then
        return string.sub(key, 3)
    end
    return key
end

local function error_message(raw, fallback)
    local e = raw.error
    if type(e) == "table" then
        local msg = non_empty_str(e.message)
        if msg then return msg end
    end
    return fallback
end

local function reply_result(line_id, result)
    return { type = "Reply", line = { id = line_id, result = result } }
end

local function reply_error(line_id, code, message)
    return {
        type = "Reply",
        line = {
            id = line_id,
            error = { code = code, message = message },
        },
    }
end

local function make_approval(raw, tool, description)
    local key = request_id_key(raw.id)
    if not key then return nil end
    pending_approvals[key] = true
    local params = raw.params
    if type(params) ~= "table" then params = {} end
    local desc = description
    if desc == nil or desc == "" then desc = "approval needed" end
    return {
        type = "Approval",
        id = key,
        tool = tool,
        input = params,
        description = desc,
        tool_use_id = str_or_empty(params.itemId),
    }
end

local function map_server_request(raw, method)
    if method == "item/commandExecution/requestApproval" then
        local params = raw.params
        if type(params) ~= "table" then params = {} end
        local desc = non_empty_str(params.reason)
            or non_empty_str(params.command)
            or "command approval"
        return make_approval(raw, "commandExecution", desc)
    end
    if method == "item/fileChange/requestApproval" then
        local params = raw.params
        if type(params) ~= "table" then params = {} end
        if params.grantRoot ~= nil then
            -- grantRoot asks for write access for the rest of the session.
            -- Never offer it as an ordinary one-time approval: decline it
            -- automatically and report why to the user.
            -- Report nothing here: the driver (codex.blood) turns this
            -- request's own params into an ApprovalDenied notice, outside
            -- model text, so no text the model wrote can forge it.
            return reply_result(raw.id, { decision = "decline" })
        end
        local desc = non_empty_str(params.reason) or "file change approval"
        return make_approval(raw, "fileChange", desc)
    end
    if method == "item/permissions/requestApproval" then
        -- No UI for extra permissions: grant the empty subset, never more.
        return reply_result(raw.id, { permissions = {} })
    end
    if method == "mcpServer/elicitation/request" then
        return reply_result(raw.id, { action = "decline" })
    end
    if method == "item/tool/requestUserInput" then
        local params = raw.params
        if type(params) ~= "table" then params = {} end
        -- Return a valid empty answer so the turn can continue, and tell the
        -- user what Codex asked.
        return {
            reply_result(raw.id, { answers = {} }),
            { type = "TextDelta", text = question_summary(params) },
        }
    end
    if method == "item/tool/call" then
        return reply_error(raw.id, -32601, "Bloodrun does not run Codex dynamic tools")
    end
    if method == "account/chatgptAuthTokens/refresh" then
        return reply_error(raw.id, -32601, "Bloodrun does not manage external ChatGPT tokens")
    end
    if method == "attestation/generate" then
        return reply_error(raw.id, -32601, "Bloodrun does not provide attestation")
    end
    if method == "execCommandApproval" or method == "applyPatchApproval" then
        return reply_error(raw.id, -32601, "legacy Codex approvals are not supported; turns use turn/start")
    end
    return reply_error(raw.id, -32601, "not supported by Bloodrun: " .. method)
end

local function clear_turn_state()
    turn_id = nil
    streamed_agent = {}
    streamed_think = {}
    open_tools = {}
    pending_approvals = {}
end

local function map_response(raw, out)
    local rid = raw.id
    local has_error = raw.error ~= nil
    if type(rid) == "string" then
        if rid == THREAD_ID then
            if has_error then
                out[#out + 1] = {
                    type = "ReadyFailed",
                    message = "codex thread failed: " .. error_message(raw, "unknown error"),
                }
                return
            end
            local result = raw.result
            if type(result) == "table" and type(result.thread) == "table" then
                local tid = non_empty_str(result.thread.id)
                if tid then
                    thread_id = tid
                    clear_turn_state()
                    out[#out + 1] = { type = "Session", id = tid }
                end
            end
            return
        end
        if rid == INIT_ID then
            return
        end
        if starts_with(rid, TURN_PREFIX) then
            if has_error then
                clear_turn_state()
                out[#out + 1] = {
                    type = "Failed",
                    message = "codex turn/start failed: " .. error_message(raw, "unknown error"),
                }
                return
            end
            local result = raw.result
            if type(result) == "table" and type(result.turn) == "table" then
                local tid = non_empty_str(result.turn.id)
                if tid then turn_id = tid end
            end
            return
        end
        if starts_with(rid, CANCEL_PREFIX) then
            return
        end
        return
    end
    return
end

local function tool_name_for(item_type)
    if item_type == "commandExecution" or item_type == "fileChange"
        or item_type == "mcpToolCall" or item_type == "dynamicToolCall"
        or item_type == "collabAgentToolCall" or item_type == "webSearch"
        or item_type == "imageView" or item_type == "subAgentActivity"
        or item_type == "imageGeneration" then
        return item_type
    end
    return nil
end

local function join_strings(list)
    if type(list) ~= "table" then return "" end
    local out = ""
    for i, part in ipairs(list) do
        if type(part) == "string" and part ~= "" then
            if out ~= "" then out = out .. "\n" end
            out = out .. part
        end
    end
    return out
end

local function emit_tool_end_if_open(item)
    local id = non_empty_str(item.id)
    if not id then return end
    if open_tools[id] then
        open_tools[id] = nil
        return { type = "ToolEnd", id = id }
    end
    return nil
end

local function emit_item_started(item, out)
    if type(item) ~= "table" then return end
    local id = non_empty_str(item.id)
    local ty = non_empty_str(item.type)
    if not id or not ty then return end
    local tool = tool_name_for(ty)
    if not tool then return end
    open_tools[id] = true
    out[#out + 1] = { type = "ToolStart", id = id, name = tool }
    out[#out + 1] = { type = "ToolArgs", id = id, input = item }
end

local function emit_item_output(item, out)
    local text = item.aggregatedOutput
    local failed = item.status == "failed" or item.status == "declined" or item.status == "cancelled"
        or (type(item.exitCode) == "number" and item.exitCode ~= 0) or item.success == false
        or type(item.error) == "table"
    if item.type == "fileChange" and type(item.changes) == "table" then
        local parts = {}
        for _, change in ipairs(item.changes) do
            if type(change) == "table" and type(change.diff) == "string" then
                parts[#parts + 1] = str_or_empty(change.path) .. "\n" .. change.diff
            end
        end
        text = table.concat(parts, "\n")
    end
    if type(item.error) == "table" then text = item.error.message or text end
    local result = item.result
    local content = type(result) == "table" and result.content or item.contentItems
    if type(content) == "table" then
        local parts = {}
        for _, part in ipairs(content) do
            if type(part) == "table" and type(part.text) == "string" then parts[#parts + 1] = part.text end
        end
        text = table.concat(parts, "\n")
    end
    if type(text) ~= "string" and type(item.exitCode) == "number" then text = "Exit code " .. item.exitCode end
    if type(text) == "string" or failed then
        out[#out + 1] = { type = "ToolOutput", id = item.id, text = str_or_empty(text), error = failed }
    end
end

-- A helper is another Codex thread; these calls start it and report on it.
local function emit_helpers(item, out)
    if item.type ~= "collabAgentToolCall" then return end
    if item.tool == "spawnAgent" and type(item.receiverThreadIds) == "table" then
        for _, id in ipairs(item.receiverThreadIds) do
            if non_empty_str(id) and not helper_threads[id] then
                helper_threads[id] = true
                out[#out + 1] = {
                    type = "Helper", id = id, state = "working",
                    task = str_or_empty(item.prompt), model = str_or_empty(item.model),
                }
            end
        end
    end
    if type(item.agentsStates) ~= "table" then return end
    for id, state in pairs(item.agentsStates) do
        if helper_threads[id] and type(state) == "table" then
            out[#out + 1] = { type = "Helper", id = id, state = str_or_empty(state.status), text = str_or_empty(state.message) }
        end
    end
end

local function emit_item_completed(item, out)
    if type(item) ~= "table" then return end
    local id = non_empty_str(item.id)
    local ty = non_empty_str(item.type)
    if not id or not ty then return end
    local tool = tool_name_for(ty)
    if tool then
        if not open_tools[id] then emit_item_started(item, out) end
        emit_item_output(item, out)
        emit_helpers(item, out)
        open_tools[id] = nil
        out[#out + 1] = { type = "ToolEnd", id = id }
        return
    end
    if ty == "agentMessage" then
        if streamed_agent[id] then
            streamed_agent[id] = nil
            return
        end
        local text = non_empty_str(item.text)
        if text then out[#out + 1] = { type = "TextDelta", text = text } end
        return
    end
    if ty == "reasoning" then
        if streamed_think[id] then
            streamed_think[id] = nil
            return
        end
        local text = join_strings(item.summary)
        if text == "" then text = join_strings(item.content) end
        if text ~= "" then out[#out + 1] = { type = "ThinkDelta", text = text } end
        return
    end
end

local function read_usage(raw)
    local params = raw.params
    if type(params) ~= "table" then return nil end
    local tu = params.tokenUsage
    if type(tu) ~= "table" then return nil end
    local u = tu.last
    if type(u) ~= "table" then u = tu.total end
    if type(u) ~= "table" then return nil end
    local input_tokens = nonneg_num(u.inputTokens)
    local cache_read = nonneg_num(u.cachedInputTokens)
    local cache_write = nonneg_num(u.cacheWriteInputTokens)
    local fresh = input_tokens - cache_read - cache_write
    if fresh < 0 then fresh = 0 end
    return {
        type = "Usage",
        usage = {
            fresh = fresh,
            cache_read = cache_read,
            cache_write = cache_write,
            output = num_or_zero(u.outputTokens),
            reasoning = num_or_zero(u.reasoningOutputTokens),
        },
    }
end

local function map_notification(raw, method, out, ctx)
    local params = raw.params
    if type(params) ~= "table" then params = {} end
    if not thread_in_scope(params) then return end

    if method == "turn/started" then
        if type(params.turn) == "table" then
            local tid = non_empty_str(params.turn.id)
            if tid then
                if turn_id and turn_id ~= tid then return end
                turn_id = tid
            end
        end
        return
    end

    if method == "turn/completed" then
        local turn = params.turn
        local status = ""
        local msg = nil
        local completed_tid = nil
        if type(turn) == "table" then
            status = str_or_empty(turn.status)
            completed_tid = non_empty_str(turn.id) or non_empty_str(params.turnId)
            if type(turn.error) == "table" then
                msg = non_empty_str(turn.error.message)
            end
        end
        if turn_id and completed_tid and turn_id ~= completed_tid then return end
        if status == "inProgress" then return end
        local cancelled = status == "interrupted"
        turn_id = nil
        clear_turn_state()
        if status == "failed" then
            out[#out + 1] = { type = "Failed", message = msg or "codex turn failed" }
        else
            out[#out + 1] = {
                type = "Done",
                reason = cancelled and "other" or "end_turn",
                cancelled = cancelled,
            }
        end
        return
    end

    if method == "item/agentMessage/delta" then
        if not turn_in_scope(params) then return end
        local text = non_empty_str(params.delta)
        if text then
            local id = non_empty_str(params.itemId)
            if id then streamed_agent[id] = true end
            out[#out + 1] = { type = "TextDelta", text = text }
        end
        return
    end

    if method == "item/reasoning/summaryTextDelta"
        or method == "item/reasoning/textDelta" then
        if not turn_in_scope(params) then return end
        local text = non_empty_str(params.delta)
        if text then
            local id = non_empty_str(params.itemId)
            if id then streamed_think[id] = true end
            out[#out + 1] = { type = "ThinkDelta", text = text }
        end
        return
    end

    if method == "item/started" then
        if not turn_in_scope(params) then return end
        emit_item_started(params.item, out)
        return
    end

    if method == "item/completed" then
        if not turn_in_scope(params) then return end
        emit_item_completed(params.item, out)
        return
    end

    if method == "thread/tokenUsage/updated" then
        if not turn_in_scope(params) then return end
        local usage = read_usage(raw)
        if usage then out[#out + 1] = usage end
        local tu = params.tokenUsage
        local last = type(tu) == "table" and tu.last
        if type(last) == "table" and nonneg_num(last.totalTokens) > 0 then
            out[#out + 1] = { type = "Context", used = last.totalTokens, size = nonneg_num(tu.modelContextWindow) }
        end
        return
    end

    if method == "turn/plan/updated" then
        if not turn_in_scope(params) then return end
        local items = {}
        if type(params.plan) == "table" then
            for _, step in ipairs(params.plan) do
                if type(step) == "table" then
                    items[#items + 1] = { type = "item", text = str_or_empty(step.step), status = str_or_empty(step.status) }
                end
            end
        end
        out[#out + 1] = { type = "Todos", items = items }
        return
    end

    if method == "error" then
        if not turn_in_scope(params) then return end
        local err = params.error
        local will_retry = type(params.willRetry) == "boolean" and params.willRetry
        if will_retry then return end
        local msg = nil
        if type(err) == "table" then msg = non_empty_str(err.message) end
        out[#out + 1] = { type = "Failed", message = msg or "codex error" }
        return
    end

    if method == "serverRequest/resolved" then
        local key = request_id_key(params.requestId)
        if key and pending_approvals[key] then
            pending_approvals[key] = nil
            if not (type(ctx) == "table" and ctx.cancel_requested == true) then
                out[#out + 1] = { type = "ApprovalCancelled", id = key }
            end
        end
        return
    end
end

function map(raw, ctx)
    if type(raw) ~= "table" then return nil end
    local method = str_or_empty(raw.method)
    if method ~= "" then
        local out = {}
        if raw.id ~= nil then
            local ev = map_server_request(raw, method)
            if type(ev) == "table" then
                if ev.type then
                    out[#out + 1] = ev
                else
                    for _, item in ipairs(ev) do
                        out[#out + 1] = item
                    end
                end
            end
        else
            map_notification(raw, method, out, ctx)
        end
        return out
    end
    if raw.result ~= nil or raw.error ~= nil then
        local out = {}
        map_response(raw, out)
        return out
    end
    return nil
end

function prompt(text)
    if not thread_id then
        error("codex thread is not ready")
    end
    turn_seq = turn_seq + 1
    return {
        {
            method = "turn/start",
            id = TURN_PREFIX .. tostring(turn_seq),
            params = {
                threadId = thread_id,
                input = { { type = "text", text = text } },
                approvalPolicy = "on-request",
                approvalsReviewer = "user",
                sandboxPolicy = { type = "readOnly", networkAccess = false },
            },
        },
    }
end

function cancel()
    if not thread_id or not turn_id then
        error("codex turn is not active")
    end
    cancel_seq = cancel_seq + 1
    return {
        {
            method = "turn/interrupt",
            id = CANCEL_PREFIX .. tostring(cancel_seq),
            params = { threadId = thread_id, turnId = turn_id },
        },
    }
end

function approval(request_id, allow, message)
    pending_approvals[request_id] = nil
    local decision = "decline"
    if allow == true then decision = "accept" end
    return {
        {
            id = raw_id_from_key(request_id),
            result = { decision = decision },
        },
    }
end
