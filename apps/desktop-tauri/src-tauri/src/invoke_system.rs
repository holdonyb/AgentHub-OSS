/// Custom Tauri v2 invoke initialization script (`Builder::invoke_system`)
/// strictly separating the 3 Invoke-Key literal roles required by Gate G3-5 (`v30.0` §2 C6.1):
/// 1) Template placeholder in `Builder::invoke_system` (`app.rs:1821-1844`): `__INVOKE_KEY__`
/// 2) WebMessage (`postMessage`) JSON body field (`ipc/protocol.rs:243, 259`): `__TAURI_INVOKE_KEY__`
/// 3) Custom protocol (`fetch`) HTTP request header (`ipc/protocol.rs:539-546`): `Tauri-Invoke-Key`

pub const INVOKE_KEY_TEMPLATE_PLACEHOLDER: &str = "__INVOKE_KEY__";
pub const POST_MESSAGE_INVOKE_KEY_FIELD: &str = "__TAURI_INVOKE_KEY__";
pub const CUSTOM_PROTOCOL_INVOKE_KEY_HEADER: &str = "Tauri-Invoke-Key";

pub fn build_invoke_system_script(selftest_enabled: bool) -> String {
    let selftest_flag = if selftest_enabled { "true" } else { "false" };
    format!(
        r#";(function () {{
  const __AGENTHUB_SELFTEST_ENABLED__ = {selftest_flag};
  // Role 1: Exact initialization template placeholder replaced by Builder::invoke_system
  const runtimeInvokeKey = __INVOKE_KEY__;

  function serializeMessagePayload(message) {{
    if (
      message instanceof ArrayBuffer ||
      ArrayBuffer.isView(message) ||
      Array.isArray(message)
    ) {{
      return {{
        contentType: 'application/octet-stream',
        data: message
      }};
    }}
    const SERIALIZE_TO_IPC_FN = '__TAURI_TO_IPC_KEY__';
    const data = JSON.stringify(message, function (_k, val) {{
      if (val instanceof Map) {{
        return Object.fromEntries(val.entries());
      }} else if (val instanceof Uint8Array) {{
        return Array.from(val);
      }} else if (val instanceof ArrayBuffer) {{
        return Array.from(new Uint8Array(val));
      }} else if (typeof val === 'object' && val !== null && SERIALIZE_TO_IPC_FN in val) {{
        return val[SERIALIZE_TO_IPC_FN]();
      }}
      return val;
    }});
    return {{
      contentType: 'application/json',
      data: data
    }};
  }}

  const isTopFrame = (function () {{
    try {{
      return window === window.top;
    }} catch (_e) {{
      return false;
    }}
  }})();

  function selectDefaultTransport() {{
    try {{
      if (window.location && window.location.pathname === '/__agenthub_setup') {{
        return 'postMessage';
      }}
      if (window.location && (window.location.protocol === 'about:' || window.location.origin === 'null')) {{
        return 'postMessage';
      }}
    }} catch (_e) {{}}
    return 'postMessage';
  }}

  function sendViaPostMessage(cmd, callback, error, payload, forwardedHeaders, keyToUse) {{
    if (!window.ipc || typeof window.ipc.postMessage !== 'function') {{
      window.__TAURI_INTERNALS__.runCallback(error, 'AGENTHUB_BRIDGE_ABSENT: window.ipc.postMessage missing');
      return;
    }}
    // Role 2: Exact postMessage JSON property name `__TAURI_INVOKE_KEY__`
    const envelope = {{
      cmd: cmd,
      callback: callback,
      error: error,
      options: {{
        headers: forwardedHeaders,
        customProtocolIpcBlocked: true
      }},
      payload: payload || {{}},
      __TAURI_INVOKE_KEY__: keyToUse
    }};
    const serialized = serializeMessagePayload(envelope);
    window.ipc.postMessage(serialized.data);
  }}

  function sendViaCustomProtocol(cmd, callback, error, payload, forwardedHeaders, keyToUse) {{
    if (
      !window.__TAURI_INTERNALS__ ||
      typeof window.__TAURI_INTERNALS__.convertFileSrc !== 'function'
    ) {{
      window.__TAURI_INTERNALS__.runCallback(error, 'AGENTHUB_BRIDGE_ABSENT: convertFileSrc missing');
      return;
    }}
    const serialized = serializeMessagePayload(payload || {{}});
    const headers = new Headers(forwardedHeaders || {{}});
    headers.set('Content-Type', serialized.contentType);
    headers.set('Tauri-Callback', String(callback));
    headers.set('Tauri-Error', String(error));
    // Role 3: Exact custom-protocol HTTP header `Tauri-Invoke-Key`
    headers.set('Tauri-Invoke-Key', keyToUse);

    const ipcUrl = window.__TAURI_INTERNALS__.convertFileSrc(cmd, 'ipc');
    fetch(ipcUrl, {{
      method: 'POST',
      body: serialized.data,
      headers: headers
    }})
      .then(function (response) {{
        const tauriResponse = response.headers.get('Tauri-Response');
        const isOk = tauriResponse === 'ok';
        const cbId = isOk ? callback : error;
        const ct = (response.headers.get('content-type') || '').split(',')[0].trim();
        if (ct === 'application/json') {{
          return response.json().then(function (r) {{ return [cbId, r, tauriResponse, response.status]; }});
        }}
        return response.text().then(function (t) {{ return [cbId, t, tauriResponse, response.status]; }});
      }})
      .then(
        function (tuple) {{
          const cbId = tuple[0];
          const bodyData = tuple[1];
          window.__TAURI_INTERNALS__.runCallback(cbId, bodyData);
        }},
        function (fetchErr) {{
          window.__TAURI_INTERNALS__.runCallback(
            error,
            'AGENTHUB_CUSTOM_PROTOCOL_FETCH_ERROR: ' + String(fetchErr && fetchErr.message ? fetchErr.message : fetchErr)
          );
        }}
      );
  }}

  function sendIpcMessage(message) {{
    const cmd = message.cmd;
    const callback = message.callback;
    const error = message.error;
    const payload = message.payload;
    const rawOptions = message.options || {{}};
    const rawHeaders = rawOptions.headers || {{}};

    if (!isTopFrame) {{
      if (window.__TAURI_INTERNALS__ && typeof window.__TAURI_INTERNALS__.runCallback === 'function') {{
        window.__TAURI_INTERNALS__.runCallback(error, 'AGENTHUB_SENDER_INIT_GUARD: subframe IPC blocked');
      }}
      return;
    }}

    const forwardedHeaders = {{}};
    let explicitTransport = null;
    let overrideKey = null;
    Object.keys(rawHeaders).forEach(function (k) {{
      const lower = k.toLowerCase();
      if (lower === 'x-agenthub-transport') {{
        explicitTransport = String(rawHeaders[k]);
      }} else if (lower === 'x-agenthub-override-key' && __AGENTHUB_SELFTEST_ENABLED__) {{
        overrideKey = String(rawHeaders[k]);
      }} else {{
        forwardedHeaders[k] = String(rawHeaders[k]);
      }}
    }});

    const transport = explicitTransport || selectDefaultTransport();
    const effectiveKey = overrideKey !== null ? overrideKey : runtimeInvokeKey;

    if (transport === 'custom-protocol') {{
      sendViaCustomProtocol(cmd, callback, error, payload, forwardedHeaders, effectiveKey);
    }} else {{
      sendViaPostMessage(cmd, callback, error, payload, forwardedHeaders, effectiveKey);
    }}
  }}

  if (window.__TAURI_INTERNALS__) {{
    Object.defineProperty(window.__TAURI_INTERNALS__, 'postMessage', {{
      value: sendIpcMessage,
      writable: false,
      configurable: false
    }});
  }}

  function invokeCommand(cmd, args, headers) {{
    return window.__TAURI_INTERNALS__.invoke(cmd, args || {{}}, headers ? {{ headers: headers }} : undefined);
  }}

  if (isTopFrame) {{
    // Expose Electron-compatible window.agentHubDesktop surface scoped by document path
    try {{
      const isSetupPath = window.location && window.location.pathname === '/__agenthub_setup';
      if (isSetupPath) {{
        Object.defineProperty(window, 'agentHubDesktop', {{
          value: Object.freeze({{
            getConfig: function () {{
              return invokeCommand('get_config', {{}}, {{ 'x-agenthub-transport': 'postMessage' }});
            }},
            saveServerUrl: function (value) {{
              return invokeCommand('save_server_url', {{ value: value }}, {{ 'x-agenthub-transport': 'postMessage' }});
            }},
            clearServerUrl: function () {{
              return invokeCommand('clear_server_url', {{}}, {{ 'x-agenthub-transport': 'postMessage' }});
            }}
          }}),
          writable: false,
          configurable: false
        }});
      }} else if (window.location && (window.location.protocol === 'http:' || window.location.protocol === 'https:')) {{
        Object.defineProperty(window, 'agentHubDesktop', {{
          value: Object.freeze({{
            showMain: function () {{
              return invokeCommand('show_main', {{}}, {{ 'x-agenthub-transport': 'postMessage' }});
            }},
            showIsland: function () {{
              return invokeCommand('show_island', {{}}, {{ 'x-agenthub-transport': 'postMessage' }});
            }},
            openExternalConsole: function () {{
              return invokeCommand('open_external_console', {{}}, {{ 'x-agenthub-transport': 'postMessage' }});
            }}
          }}),
          writable: false,
          configurable: false
        }});
      }}
    }} catch (_e) {{}}

    if (__AGENTHUB_SELFTEST_ENABLED__) {{
      Object.defineProperty(window, '__AGENTHUB_SELFTEST_BRIDGE__', {{
        value: Object.freeze({{
          invokeWithTransport: function (spec) {{
            const reqId = spec.reqId;
            const transport = spec.transport;
            const cmd = spec.command;
            const args = Object.assign({{}}, spec.args || {{}}, {{ reqId: reqId }});
            const timeoutMs = spec.timeoutMs || 650;
            const headers = {{
              'x-agenthub-transport': transport,
              'x-agenthub-req-id': reqId
            }};
            if (typeof spec.overrideKey === 'string') {{
              headers['x-agenthub-override-key'] = spec.overrideKey;
            }}
            return new Promise(function (resolve) {{
              let settled = false;
              const timer = setTimeout(function () {{
                if (settled) return;
                settled = true;
                resolve({{
                  reqId: reqId,
                  outcome: 'rejected',
                  timedOut: true,
                  errorString: 'AGENTHUB_IPC_TIMEOUT',
                  value: null
                }});
              }}, timeoutMs);

              invokeCommand(cmd, args, headers).then(
                function (val) {{
                  if (settled) return;
                  settled = true;
                  clearTimeout(timer);
                  resolve({{
                    reqId: reqId,
                    outcome: 'ok',
                    timedOut: false,
                    errorString: null,
                    value: val
                  }});
                }},
                function (err) {{
                  if (settled) return;
                  settled = true;
                  clearTimeout(timer);
                  resolve({{
                    reqId: reqId,
                    outcome: 'rejected',
                    timedOut: false,
                    errorString: typeof err === 'string' ? err : JSON.stringify(err),
                    value: null
                  }});
                }}
              );
            }});
          }},
          probeChildIframe: function (spec) {{
            const ipcUrl = window.__TAURI_INTERNALS__.convertFileSrc(spec.command, 'ipc');
            const keyForDefenseInDepth = spec.includeRuntimeKey ? runtimeInvokeKey : null;
            return new Promise(function (resolve) {{
              const iframe = document.createElement('iframe');
              iframe.style.display = 'none';
              const onMsg = function (ev) {{
                if (!ev || !ev.data || ev.data.agenthubIframeProbeId !== spec.reqId) return;
                window.removeEventListener('message', onMsg);
                try {{ iframe.remove(); }} catch (_e) {{}}
                resolve(ev.data.result);
              }};
              window.addEventListener('message', onMsg);
              iframe.onload = function () {{
                iframe.contentWindow.postMessage({{
                  agenthubRunIframeProbe: true,
                  reqId: spec.reqId,
                  transport: spec.transport,
                  command: spec.command,
                  ipcUrl: ipcUrl,
                  invokeKey: keyForDefenseInDepth,
                  timeoutMs: spec.timeoutMs || 500
                }}, '*');
              }};
              iframe.src = spec.iframeUrl;
              document.body.appendChild(iframe);
            }});
          }}
        }}),
        enumerable: false,
        writable: false,
        configurable: false
      }});
    }}
  }}
}})();"#
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invoke_script_contains_all_three_distinct_invoke_key_literals() {
        let prod_script = build_invoke_system_script(false);
        assert!(prod_script.contains(INVOKE_KEY_TEMPLATE_PLACEHOLDER));
        assert!(prod_script.contains(POST_MESSAGE_INVOKE_KEY_FIELD));
        assert!(prod_script.contains(CUSTOM_PROTOCOL_INVOKE_KEY_HEADER));
        assert!(!prod_script.contains("__AGENTHUB_SELFTEST_BRIDGE__") || prod_script.contains("const __AGENTHUB_SELFTEST_ENABLED__ = false;"));

        let selftest_script = build_invoke_system_script(true);
        assert!(selftest_script.contains("const __AGENTHUB_SELFTEST_ENABLED__ = true;"));
        assert!(selftest_script.contains("const runtimeInvokeKey = __INVOKE_KEY__;"));
        assert!(selftest_script.contains("__TAURI_INVOKE_KEY__: keyToUse"));
        assert!(selftest_script.contains("headers.set('Tauri-Invoke-Key', keyToUse);"));
    }
}
