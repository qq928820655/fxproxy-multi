"""Local web control panel for fxproxy (multi-account).

Run ``fxproxy web`` to open a dashboard at http://127.0.0.1:8765 where you can
add/remove accounts, switch the balancing strategy, start/stop the proxy,
switch egress country, and watch aggregate quota — no command line needed.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import socket
import time
from concurrent.futures import ThreadPoolExecutor
import urllib.request
import webbrowser
from pathlib import Path

from aiohttp import web

from . import config as cfgmod
from .guardian import (GuardianClient, NotEnrolledError, TokenPool,
                       set_default_user_agent, apply_user_agent)
from .proxyserver import NodePicker, ProxyServer

# fxa_auth（curl_cffi + pyfxa）只在登录时才用，延迟导入：
# 机房无头环境只做代理调度不该被登录依赖拖累。
def _fxa():
    from . import fxa_auth
    return fxa_auth


def _updater():
    from . import updater
    return updater


def _looks_structured_credentials(text: str) -> bool:
    """整段输入是不是「一份凭证文本」而不是单个 token。

    插件导出的 JSON 一定带 {}，Cookie 头一定带 = 和 ;，列表一定有换行或制表符。
    单个 token 不带这些字符。只按这组特征判断，不去校验长度或位数 ——
    否则像测试桩里的短 token 会被误判成结构化文本而改道。
    """
    t = (text or "").strip()
    if not t:
        return False
    if len(t) > 512:
        return True
    return any(ch in t for ch in "{};\t\r\n=")


def _login_dep_hint() -> str:
    """缺登录依赖时给出一条能直接复制执行的命令。

    用当前进程自己的解释器路径，避免用户猜"装到哪个 python 里去了"。
    国内直连 pypi 常超时，带上清华源。
    """
    import sys as _sys
    return (f'"{_sys.executable}" -m pip install -i '
            f'https://pypi.tuna.tsinghua.edu.cn/simple '
            f'"curl_cffi>=0.7" "pyfxa>=0.8"')


def _port_free(host: str, port: int) -> bool:
    """端口能不能被 bind。先 connect 探测监听者，再试 bind。

    只 bind 不 connect 会在 Windows 上误判（SO_REUSEADDR 语义不同），
    只 connect 又会漏掉「被非监听 socket 占住」的情况，两步都做。
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.35)
        if s.connect_ex((host, port)) == 0:
            return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def _pick_free_ports(start: int = 18095, span: int = 200) -> tuple[int, int]:
    """给临时测速实例挑一对相邻空闲端口。

    原来写死 8095/8096，撞上用户自己的服务时测速直接失败，还不容易看出原因。
    """
    port = start
    for _ in range(span):
        if _port_free("127.0.0.1", port) and _port_free("127.0.0.1", port + 1):
            return port, port + 1
        port += 2
    raise RuntimeError(f"从 {start} 起找不到一对空闲端口，测速跳过")

PAGE = r"""<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>fxproxy 控制面板</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; font-family: system-ui, "Segoe UI", "PingFang SC", sans-serif;
         background:#0e1116; color:#e6edf3; }
  .wrap { max-width:760px; margin:0 auto; padding:24px 18px 60px; }
  h1 { font-size:20px; margin:0 0 4px; }
  .sub { color:#8b949e; font-size:13px; margin-bottom:20px; }
  .hd { display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; }
  .hdact { display:flex; gap:8px; }
  .mask { position:fixed; inset:0; background:rgba(0,0,0,.55); display:flex;
          align-items:center; justify-content:center; padding:18px; z-index:50; }
  .dialog { width:100%; max-width:360px; background:#161b22; border:1px solid #30363d;
            border-radius:12px; padding:20px; box-shadow:0 8px 30px rgba(0,0,0,.5); }
  .dialog h3 { margin:0 0 14px; font-size:16px; }
  .dialog label { display:block; margin:10px 0 5px; }
  .dialog input { width:100%; }
  .dialog .dmsg { min-height:18px; margin-top:10px; font-size:12px; color:#f85149; }
  .card { background:#161b22; border:1px solid #30363d; border-radius:12px;
          padding:18px; margin-bottom:16px; }
  .card h2 { font-size:14px; margin:0 0 12px; color:#e6edf3; }
  .row { display:flex; align-items:center; gap:12px; flex-wrap:wrap; }
  label { font-size:13px; color:#8b949e; }
  select, button, input { font-size:14px; border-radius:8px; border:1px solid #30363d;
          padding:9px 12px; background:#0d1117; color:#e6edf3; }
  input { min-width:180px; }
  /* checkbox 不能吃 input 的 min-width / padding，否则会被拉成一条长条 */
  input[type=checkbox] { min-width:0; width:auto; padding:0; margin:0; accent-color:#2ea043; }
  input::placeholder { color:#6e7681; }
  button { cursor:pointer; border-color:#2ea043; }
  button.primary { background:#238636; border-color:#2ea043; color:#fff; font-weight:600; }
  button.stop { background:#da3633; border-color:#f85149; color:#fff; font-weight:600; }
  button.danger { background:#3d1b1b; border-color:#8b3a3a; color:#ff9b9b; }
  button.sm { padding:5px 10px; font-size:12px; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .dropdown { position:relative; display:inline-block; }
  .dropdown .menu { display:none; position:absolute; right:0; top:calc(100% + 4px);
          min-width:180px; background:#161b22; border:1px solid #30363d; border-radius:6px;
          box-shadow:0 8px 24px rgba(0,0,0,.5); z-index:20; overflow:hidden; }
  .dropdown.open .menu { display:block; }
  .dropdown .menu button { display:block; width:100%; text-align:left; border:0;
          border-radius:0; background:transparent; padding:8px 12px; font-size:13px; }
  .dropdown .menu button:hover:not(:disabled) { background:#21262d; }
  .dropdown .menu button:disabled { opacity:.45; cursor:not-allowed; }
  .dropdown .menu .hint { color:#8b949e; font-size:11px; padding:0 12px 6px; }
  .dropdown .menu .sep { height:1px; background:#30363d; margin:4px 0; }
  #flash { position:fixed; left:50%; bottom:24px; transform:translateX(-50%);
          background:#238636; color:#fff; padding:8px 16px; border-radius:6px;
          font-size:13px; box-shadow:0 6px 20px rgba(0,0,0,.5); z-index:100;
          opacity:0; pointer-events:none; transition:opacity .2s; }
  #flash.show { opacity:1; }
  .pill { display:inline-block; padding:3px 10px; border-radius:999px; font-size:12px;
          font-weight:600; white-space:nowrap; }
  .on { background:#238636; color:#fff; }
  .off { background:#484f58; color:#fff; }
  .cool { background:#9e6a03; color:#fff; }
  .kv { display:flex; justify-content:space-between; padding:6px 0;
        border-bottom:1px dashed #21262d; font-size:14px; }
  .kv:last-child { border-bottom:0; }
  .kv b { color:#e6edf3; font-weight:600; }
  .bar { height:8px; background:#21262d; border-radius:999px; overflow:hidden; margin-top:6px; }
  .bar > i { display:block; height:100%; background:#2ea043; }
  code { background:#0d1117; padding:2px 6px; border-radius:6px; font-size:13px; }
  .muted { color:#8b949e; font-size:12px; margin-top:8px; }
  .egress { font-size:15px; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px 6px; border-bottom:1px solid #21262d; }
  th { color:#8b949e; font-weight:600; font-size:12px; }
  td .bar { margin-top:4px; }
  .nodescroll { max-height:320px; overflow:auto; margin-top:10px; }  .nodescroll thead th { position:sticky; top:0; background:#161b22; z-index:1; }
  /* 订阅地址：标签一行、地址一行，复制按钮只留图标，长 URL 才能完整显示 */
  .suburl { margin-top:10px; }
  .suburl > label { display:block; margin-bottom:5px; }
  .subline { display:flex; align-items:center; gap:8px; }
  .subline code { flex:1 1 auto; min-width:0; display:block; word-break:break-all;
                  font-size:12px; line-height:1.55; }
  button.icon { flex:0 0 auto; padding:6px; line-height:0; background:#0d1117;
                border-color:#30363d; color:#8b949e; }
  button.icon:hover { color:#e6edf3; border-color:#2ea043; }
  button.icon.done { color:#3fb950; border-color:#2ea043; }
  td.lat-fast { color:#3fb950; font-weight:600; }
  td.lat-mid  { color:#d29922; font-weight:600; }
  td.lat-slow { color:#e3853c; font-weight:600; }
  td.lat-fail { color:#f85149; font-weight:600; }
  th.sortable { cursor:pointer; user-select:none; white-space:nowrap; }
  th.sortable:hover { color:#c9d1d9; }
  th.sortable .arrow { color:#484f58; margin-left:3px; font-size:10px; }
  th.sortable.on .arrow { color:#58a6ff; }
  /* ---- 主 tab ---- */
  .tabs { display:flex; gap:6px; margin:20px 0 0; border-bottom:1px solid #21262d; flex-wrap:wrap; }
  .tab { background:transparent; border:1px solid transparent; border-bottom:none; color:#8b949e;
         padding:9px 18px; border-radius:8px 8px 0 0; cursor:pointer; font-size:14px; line-height:1.2; }
  .tab:hover { color:#c9d1d9; background:#161b22; }
  .tab.on { color:#58a6ff; background:#0d1117; border-color:#21262d; position:relative; top:1px; font-weight:600; }
  /* 面板块隐藏用 !important：#loginCard 自身还有内联 display，不能让它压过 tab 切换 */
  [data-pane][hidden] { display:none !important; }
  .proxyaddr .pa { display:inline-block; margin-right:16px; }
  @media (max-width:600px) {
    .tab { padding:8px 12px; font-size:13px; }
    /* 手机上 6 列的账号表会把页面撑出屏幕（整页左右滚），改成一行一张卡 */
    .wrap { padding:18px 12px 48px; }
    .card { padding:14px; }
    .card h2 { font-size:13px; }
    .row { gap:8px; }
    input, select { min-width:0; max-width:100%; }
    .row > input, .row > select { flex:1 1 100%; }
    .row > button { flex:1 1 auto; }
    table.acct { font-size:13px; }
    table.acct thead { display:none; }
    table.acct, table.acct tbody, table.acct tr, table.acct td { display:block; width:auto; }
    table.acct tr { border:1px solid #30363d; border-radius:10px;
                    padding:8px 12px; margin:0 0 10px; }
    table.acct td { border:0; padding:4px 0; display:flex; align-items:center;
                    justify-content:space-between; gap:10px; }
    /* 左侧小标签由 data-l 提供，不再依赖表头 */
    table.acct td[data-l]::before { content:attr(data-l); color:#8b949e; font-size:12px;
                                    flex:0 0 auto; }
    table.acct td.mail { font-size:13px; word-break:break-all; justify-content:flex-start; }
    table.acct td.mail::before { content:none; }
    table.acct td.num::after { content:attr(data-v); margin-left:auto; font-variant-numeric:tabular-nums; }
    table.acct td.quota { display:block; }
    table.acct td.quota::before { display:block; margin-bottom:3px; }
    table.acct td.quota .bar { margin-top:6px; }
    /* 节点表同理：列太多，窄屏改成一行一个节点 */
    .nodescroll { max-height:none; overflow:visible; }
    table.nodes thead { display:none; }
    table.nodes, table.nodes tbody, table.nodes tr, table.nodes td { display:block; width:auto; }
    table.nodes tr { border:1px solid #30363d; border-radius:10px;
                     padding:8px 12px; margin:0 0 10px; }
    table.nodes td { border:0; padding:3px 0; display:flex; align-items:center;
                     justify-content:space-between; gap:10px; }
    table.nodes td[data-l]::before { content:attr(data-l); color:#8b949e; font-size:12px; }
    table.nodes td.nname { font-weight:600; }
    table.nodes td.nname::before, table.nodes td.nhost::before { content:none; }
    table.nodes td.nhost { justify-content:flex-start; flex-wrap:wrap; font-size:12px;
                           word-break:break-all; }
    table.nodes td.nhost .muted { margin:0 0 0 6px; font-size:11px; }
    table.nodes td.nact { display:flex; gap:8px; padding-top:8px; }
    table.nodes td.nact button { flex:1 1 0; }
    /* 移动端把 HTTP / SOCKS5 分成两行显示 */
    .proxyaddr .pa { display:block; margin-right:0; line-height:1.8; }
  }
</style>
</head>
<body>
<div id="flash"></div>
<div class="wrap">
  <div class="hd">
    <h1>fxproxy 控制面板</h1>
    <div class="hdact">
      <button id="pwdBtn" class="sm">修改密码</button>
      <button id="logoutBtn" class="sm">退出</button>
    </div>
  </div>
  <div class="sub">Firefox IP Protection · 多账号池 · 每账号每月 50GB 落地代理</div>

  <div class="tabs" role="tablist">
    <button class="tab on" data-tab="run" role="tab">运行管理</button>
    <button class="tab" data-tab="acct" role="tab">账户设置</button>
    <button class="tab" data-tab="sys" role="tab">系统设置</button>
  </div>

  <div class="card" data-pane="run">
    <h2>运行状态</h2>
    <div class="row">
      <span>状态：</span><span id="state" class="pill off">未运行</span>
      <span id="listen" class="muted"></span>
    </div>
    <div class="row" style="margin-top:14px;">
      <label>出口国家</label>
      <select id="country"><option value="">任意</option></select>
      <button id="startBtn" class="primary">启动</button>
      <button id="stopBtn" class="stop" disabled>停止</button>
      <button id="testBtn">测试出口 IP</button>
      <button id="anyBtn" class="sm" style="display:none">恢复任意出口</button>
    </div>
    <div id="nodeWarn" style="display:none;margin-top:8px;color:#f0b400;font-size:13px;"></div>
    <div id="egress" class="egress muted"></div>

    <div style="border-top:1px solid #21262d;margin-top:14px;padding-top:12px;">
      <div class="row" style="margin-top:0;">
        <label>总额度</label>
        <b id="qUsed" style="font-size:14px;">—</b>
        <span id="qPct" class="muted" style="margin-top:0;font-size:12px;"></span>
        <button id="qRefresh" class="sm">刷新额度</button>
      </div>
      <div class="bar" style="height:8px;"><i id="qBar" style="width:0%"></i></div>
      <div class="muted" id="qSub" style="font-size:12px;margin-top:6px;">账号池为空</div>
    </div>
  </div>

  <div class="card" data-pane="sys">
    <h2>端口</h2>
    <div class="row">
      <label>端口</label>
      HTTP <input id="httpPort" type="number" min="1" max="65535" inputmode="numeric"
                  style="width:96px;min-width:0;padding:6px 8px;">
      SOCKS5 <input id="socksPort" type="number" min="1" max="65535" inputmode="numeric"
                    style="width:96px;min-width:0;padding:6px 8px;">
      <button id="portBtn" class="sm">应用</button>
      <span id="portMsg" class="muted" style="margin-top:0;"></span>
    </div>
    <div class="muted" style="font-size:12px;margin-top:2px;">
      8080 / 1080 常见冲突（Tomcat、Jenkins、各类 dev server）。改完点「应用」，
      运行中的代理会按新端口自动重启；订阅里的端口一并跟着变。
    </div>
    <div style="border-top:1px solid #21262d;margin-top:14px;padding-top:12px;">
      <div class="muted">在浏览器 / 系统里把代理设为：</div>
      <div class="proxyaddr" style="margin-top:6px;">
        <span class="pa">HTTP：<code id="httpAddr">127.0.0.1:8080</code></span>
        <span class="pa">SOCKS5：<code id="socksAddr">127.0.0.1:1080</code></span>
      </div>
      <div class="muted" style="font-size:12px;margin-top:4px;">
        两个是同一后端的两个入口，任选其一：浏览器 / 系统代理 / 指纹浏览器填
        <b>HTTP <span id="httpPortTxt">8080</span></b>；
        只认 SOCKS5 的客户端（Telegram、部分爬虫库、<code>curl --socks5</code>）填
        <b>SOCKS5 <span id="socksPortTxt">1080</span></b>。
      </div>
    </div>
  </div>

  <div class="card" data-pane="sys">
    <h2>版本与更新</h2>
    <div>
      <div class="row">
        <label>版本</label>
        <span id="verNow" class="pill off">—</span>
        <span id="verLatest" class="muted" style="margin-top:0;"></span>
        <button id="verCheck" class="sm">检查更新</button>
        <button id="verUpdate" class="primary sm" disabled>一键更新</button>
      </div>
      <div class="row" style="margin-top:8px;">
        <label>GitHub 代理</label>
        <input id="ghProxy" placeholder="http://127.0.0.1:7890（留空直连）"
               style="min-width:0;flex:1;padding:6px 8px;font-size:13px;">
      </div>
      <div id="verMsg" class="muted" style="font-size:12px;margin-top:4px;">
        更新只替换代码目录，<code>config.json</code>、<code>.venv</code>、<code>.run</code> 都不动。
      </div>
      <pre id="verLog" style="display:none;max-height:160px;overflow:auto;background:#0d1117;
           border:1px solid #21262d;border-radius:8px;padding:8px;font-size:11px;line-height:1.5;
           color:#8b949e;margin-top:8px;white-space:pre-wrap;word-break:break-all;"></pre>
    </div>
  </div>

  <div class="card" data-pane="run">
    <h2>节点列表 <span id="nodeCount" class="muted"></span></h2>
    <div class="row">
      <button id="probeBtn" class="sm">测试全部节点延迟</button>
      <button id="egressBtn" class="sm">探测出口 IP</button>
      <span id="probeMsg" class="muted"></span>
    </div>
    <div class="nodescroll">
      <table class="nodes">
        <thead><tr>
          <th class="sortable" data-key="name" onclick="sortNodes('name')">国家<span class="arrow"></span></th>
          <th class="sortable" data-key="host" onclick="sortNodes('host')">节点主机<span class="arrow"></span></th>
          <th class="sortable" data-key="port" onclick="sortNodes('port')">端口<span class="arrow"></span></th>
          <th class="sortable" data-key="latency" onclick="sortNodes('latency')">延迟<span class="arrow"></span></th>
          <th class="sortable" data-key="bandwidth" onclick="sortNodes('bandwidth')">带宽<span class="arrow"></span></th>
          <th></th>
        </tr></thead>
        <tbody id="nodeBody"><tr><td colspan="6" class="muted">加载中…</td></tr></tbody>
      </table>
    </div>
    <div class="muted" style="font-size:12px;margin-top:6px;">
      「设为出口」固定走该节点；「测速」经该节点下载 8MB 计带宽（约 3-20 秒）。
    </div>
  </div>

  <div class="card" data-pane="acct">
    <h2>账号池 <span id="acctCount" class="muted"></span></h2>
    <div class="row" style="margin-bottom:12px;">
      <label>调度策略</label>
      <select id="strategy">
        <option value="round-robin">轮询（均匀分摊）</option>
        <option value="quota">配额优先（剩余多的优先）</option>
        <option value="failover">主备（失败才切下一个）</option>
      </select>
      <button id="strategyBtn" class="sm">应用策略</button>
      <button id="refreshQuotaBtn" class="sm">刷新配额</button>
      <button id="selAllBtn" class="sm">全选</button>
      <div class="dropdown" id="exportDd">
        <button id="exportBtn" class="sm" disabled>导出选中 ▾</button>
        <div class="menu" id="exportMenu">
          <button data-mode="token" data-action="file">refresh_token</button>
          <button data-mode="cookie" data-action="file">Cookie / 插件导出</button>
          <button data-mode="password" data-action="file" disabled title="登录后仅保存 refresh_token，未保存密码">邮箱 + 密码（不可用）</button>
          <button data-mode="session" data-action="file" disabled title="登录后仅保存 refresh_token，未保存 sessionToken">sessionToken（不可用）</button>
          <div class="sep"></div>
          <button data-mode="token" data-action="copy">复制 refresh_token</button>
          <button data-mode="cookie" data-action="copy">复制 Cookie / 插件导出</button>
          <button data-mode="password" data-action="copy" disabled title="登录后仅保存 refresh_token，未保存密码">复制 邮箱 + 密码（不可用）</button>
          <button data-mode="session" data-action="copy" disabled title="登录后仅保存 refresh_token，未保存 sessionToken">复制 sessionToken（不可用）</button>
        </div>
      </div>
      <button id="addToggle" class="primary sm">+ 添加账号</button>
    </div>
    <div class="row" style="margin-bottom:12px;">
      <label style="display:inline-flex;align-items:center;gap:8px;">
        出口强制 IPv4 <input type="checkbox" id="forceIpv4">
      </label>
      <span class="muted" style="font-size:12px;">域名先在本机解析为 IPv4 再连目标，出口 IP 走 IPv4；纯 IPv6 站点会连不上</span>
    </div>
    <div class="row" style="margin-bottom:12px;">
      <label style="display:inline-flex;align-items:center;gap:8px;">
        伪装 Firefox UA <input type="checkbox" id="spoofUa">
      </label>
      <span class="muted" style="font-size:12px;">仅控制面请求（刷新 token/取 pass/节点列表）换成 Firefox UA，降低 python-requests 指纹；不影响代理流量</span>
    </div>
    <table class="acct">
      <thead><tr><th><input type="checkbox" id="selAll" title="全选"></th><th>#</th><th>邮箱</th><th>uid</th><th>状态</th><th>已用 / 月度</th><th></th></tr></thead>
      <tbody id="acctBody"><tr><td colspan="7" class="muted">加载中…</td></tr></tbody>
    </table>
    <div class="kv" style="margin-top:10px;"><span>总剩余</span><b id="totalRemain">—</b></div>
  </div>

  <div class="card" id="loginCard" data-pane="acct" style="display:none;">
    <h2>添加账号 <button id="addClose" class="sm" style="float:right;font-weight:400;">收起</button></h2>
    <div class="row">
      <label>方式</label>
      <select id="loginMode">
        <option value="cookie">Cookie / 插件导出（推荐）</option>
        <option value="token">直接粘贴 refresh_token（最稳）</option>
        <option value="password">邮箱 + 密码</option>
        <option value="session">sessionToken</option>
      </select>
    </div>
    <div id="rtFields" class="row" style="margin-top:10px; display:none;">
      <input id="refreshToken" placeholder="粘贴 refresh_token (hex)" style="width:100%;">
    </div>
    <div id="pwFields" class="row" style="margin-top:10px; display:none;">
      <input id="email" type="email" placeholder="FxA 邮箱">
      <input id="password" type="password" placeholder="FxA 密码">
    </div>
    <div id="stFields" class="row" style="margin-top:10px; display:none;">
      <input id="sessionToken" placeholder="粘贴 sessionToken (hex)" style="width:100%;">
    </div>
    <div id="ckFields" style="margin-top:10px;">
      <textarea id="cookieData" rows="5" style="width:100%;box-sizing:border-box;font-family:ui-monospace,Consolas,monospace;font-size:12px;" placeholder="粘贴 Chrome 插件导出的 JSON，或 sessionToken=xxx Cookie 头，可一次贴多个"></textarea>
      <div class="muted" style="font-size:12px;margin-top:4px;">住宅 IP 登录 → 点插件「提取并复制」→ 粘贴到这里。支持插件 JSON / Cookie 头 / 多个 token，批量自动入池。</div>
    </div>
    <div class="row" style="margin-top:10px;">
      <button id="loginBtn" class="primary">添加账号</button>
      <button id="browserBtn">浏览器登录（推荐新用户）</button>
      <span id="loginMsg" class="muted"></span>
    </div>
    <div class="muted">新账号追加进池；重复账号自动忽略。邮箱密码登录常被 Mozilla 风控拦（406），最省事是粘贴 refresh_token。</div>
  </div>

  <div class="card" data-pane="sys">
    <h2>订阅与导出</h2>
    <div class="suburl">
      <label for="subUrl">Clash / Mihomo 订阅</label>
      <div class="subline">
        <code id="subUrl">—</code>
        <button id="copySubBtn" class="icon" title="复制订阅地址" aria-label="复制订阅地址">
          <svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor"
               stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
            <rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/>
            <path d="M10.5 3.2V3A1.5 1.5 0 0 0 9 1.5H3A1.5 1.5 0 0 0 1.5 3v6A1.5 1.5 0 0 0 3 10.5h.2"/>
          </svg>
        </button>
      </div>
      <div id="subWarn" class="muted" style="display:none;color:#f0b400;font-size:12px;margin-top:6px;"></div>
    </div>
    <div class="suburl">
      <label for="provUrl">mihomo provider</label>
      <div class="subline">
        <code id="provUrl">—</code>
        <button id="copyProvBtn" class="icon" title="复制 provider 地址" aria-label="复制 provider 地址">
          <svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="currentColor"
               stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round">
            <rect x="5.5" y="5.5" width="8" height="8" rx="1.5"/>
            <path d="M10.5 3.2V3A1.5 1.5 0 0 0 9 1.5H3A1.5 1.5 0 0 0 1.5 3v6A1.5 1.5 0 0 0 3 10.5h.2"/>
          </svg>
        </button>
      </div>
    </div>
    <div class="muted" style="font-size:12px;margin-top:4px;">
      上面的 URL 填进 Clash/Mihomo 的「订阅链接」导入。异机导入需让面板监听 0.0.0.0
      并配置 <code>sub_server</code> 为本机可达 IP，否则订阅里的 127.0.0.1 指向客户端自己。<br>
      不想让 mihomo 覆盖你自己的 <code>port</code>/<code>rules</code>，就把 provider 那个地址填进
      <code>proxy-providers</code> 的 <code>url</code>，它只返回 <code>proxies</code> 段。
    </div>
    <div class="row" style="margin-top:14px;">
      <button id="copyCfgBtn">复制配置（config.json）</button>
      <span id="copyMsg" class="muted"></span>
    </div>
    <div class="muted" style="margin-top:6px;font-size:12px;">
      含全部 refresh_token，可粘到服务器的 <code>~/.config/fxproxy/config.json</code>（对外用记得把 host 改成 0.0.0.0）。——凭证是私密信息，别外传。
    </div>
  </div>

  <div id="pwdMask" class="mask" style="display:none">
    <div class="dialog">
      <h3>修改面板密码</h3>
      <label for="pwdOld">原密码</label>
      <input id="pwdOld" type="password" autocomplete="current-password">
      <label for="pwdNew">新密码</label>
      <input id="pwdNew" type="password" autocomplete="new-password">
      <label for="pwdNew2">确认新密码</label>
      <input id="pwdNew2" type="password" autocomplete="new-password">
      <div class="dmsg" id="pwdMsg"></div>
      <div class="row" style="justify-content:flex-end;margin-top:6px;">
        <button id="pwdCancel" class="sm">取消</button>
        <button id="pwdSave" class="primary sm">保存</button>
      </div>
    </div>
  </div>
</div>
<script>
const $ = id => document.getElementById(id);
function fmt(b){ if(b==null) return "—"; const u=["B","KiB","MiB","GiB","TiB"]; let i=0,v=b;
  while(v>=1024&&i<u.length-1){v/=1024;i++;} return v.toFixed(v<10&&i>0?2:0)+u[i]; }

// ---------------------------------------------------------------- 主 tab
// 单页拆三块：运行管理 / 账户设置 / 系统设置。DOM 里各卡片用 data-pane 归属，
// 切换只改 hidden —— 元素不销毁，正在跑的轮询和输入内容都不受打扰。
const TAB_NAMES = ["run", "acct", "sys"];
function switchTab(name, silent){
  if(TAB_NAMES.indexOf(name) < 0) name = "run";
  TAB_NAMES.forEach(t => {
    const on = (t === name);
    document.querySelectorAll('[data-pane="' + t + '"]').forEach(el => { el.hidden = !on; });
    const btn = document.querySelector('.tab[data-tab="' + t + '"]');
    if(btn) btn.classList.toggle("on", on);
  });
  // 刷新后停在同一个 tab 上，不用每次手动点回去
  try { history.replaceState(null, "", "#" + name); } catch(e) {}
  if(!silent && name === "acct") loadAccounts();
}
document.querySelectorAll('.tab[data-tab]').forEach(b => {
  b.onclick = () => switchTab(b.getAttribute("data-tab"));
});

let NODE_COUNTS = {};
let NODE_LABELS = {};
async function loadServers(){
  try{
    const r = await timeoutFetch("/api/servers", null, 25000); const d = await r.json();
    const sel = $("country");
    const cur = sel.value;
    sel.innerHTML = '<option value="">任意（全球节点）</option>';
    NODE_COUNTS = {}; NODE_LABELS = {};
    const groups = {};
    (d.countries||[]).forEach(c => {
      NODE_COUNTS[c.code] = c.nodes;
      NODE_LABELS[c.code] = c.name;
      (groups[c.continent||"其他"] ||= []).push(c);
    });
    const order = ["亚洲","欧洲","北美洲","南美洲","非洲","大洋洲","特殊","其他"];
    order.filter(k => groups[k]).forEach(cont => {
      const og = document.createElement("optgroup"); og.label = cont;
      groups[cont].forEach(c => {
        const o=document.createElement("option");
        o.value=c.code; o.textContent=c.name+" ("+c.code+") · "+c.nodes+" 节点";
        og.appendChild(o);
      });
      sel.appendChild(og);
    });
    if(cur && $(`country option[value="${cur}"]`)) sel.value = cur;
    if(d.error){ $("nodeWarn").style.display="block";
      $("nodeWarn").textContent="⚠ 节点列表加载失败："+d.error; }
    updateNodeWarn();
  }catch(e){
    $("nodeWarn").style.display="block";
    $("nodeWarn").textContent="⚠ 节点列表加载失败："+e;
  }
}
function updateNodeWarn(){
  const code = $("country").value, n = NODE_COUNTS[code];
  if(code && n === 1){
    $("nodeWarn").style.display = "block";
    const nm = NODE_LABELS[code]||code;
    $("nodeWarn").textContent = `⚠ ${nm} 仅 1 个节点，偶发超时无法自动切换，建议改用美国 / 英国 / 德国。`;
  } else { $("nodeWarn").style.display = "none"; }
}
function latClass(n){
  if(n.ok === false || n.latency_ms == null) return "lat-fail";
  if(n.latency_ms < 100) return "lat-fast";
  if(n.latency_ms < 250) return "lat-mid";
  return "lat-slow";
}
function latText(n){
  if(n.ok === false || n.latency_ms == null) return "超时";
  return n.latency_ms + " ms";
}
let NODE_DATA = [], NODE_PROBE = false;
let SORT = {key:null, dir:1};
function _sortVal(n,key){
  if(key==="port") return Number(n.port)||0;
  if(key==="latency") return (n.ok===false||n.latency_ms==null)?0:n.latency_ms;
  if(key==="bandwidth") return (n.mbps==null)?0:n.mbps;
  if(key==="name") return n.name||"";
  if(key==="host") return n.host||"";
  return 0;
}
function _sortUnknown(n,key){
  if(key==="latency") return n.ok===false||n.latency_ms==null;
  if(key==="bandwidth") return n.mbps==null;
  return false;
}
function renderNodeRows(){
  const body = $("nodeBody");
  let arr = NODE_DATA.slice();
  if(SORT.key){
    arr.sort((a,b)=>{
      const ua=_sortUnknown(a,SORT.key), ub=_sortUnknown(b,SORT.key);
      if(ua!==ub) return ua?1:-1;
      // 禁用节点始终排在启用节点之后
      if(!!a.disabled !== !!b.disabled) return a.disabled?1:-1;
      const va=_sortVal(a,SORT.key), vb=_sortVal(b,SORT.key);
      let c = (typeof va==="string") ? va.localeCompare(vb,"zh-Hans")
                                     : (va<vb?-1:va>vb?1:0);
      return c*SORT.dir;
    });
  } else {
    arr.sort((a,b)=> (a.disabled?1:0)-(b.disabled?1:0));
  }
  const probe = NODE_PROBE;
  const rows = arr.map(n => {
    const lat = `<td class="${latClass(n)}" data-l="延迟">${probe?latText(n):"—"}</td>`;
    const mb = n.mbps;
    let bw = `<td id="bw-${n.host}" class="muted" data-l="带宽">—</td>`;
    if(mb != null){
      bw = mb >= 5
        ? `<td data-l="带宽"><span class="${mb>=15?'pill on':''}" style="${mb>=15||mb<5?'':'color:#d29922'}" id="bw-${n.host}">${mb} Mbps</span></td>`
        : `<td data-l="带宽"><span class="pill off" id="bw-${n.host}">${mb} Mbps</span></td>`;
    }
    const cur = (n.host === CURRENT_NODE);
    const off = !!n.disabled;
    const ipLine = n.egress_ip ? `<div class="muted" style="font-size:11px;">出口 ${n.egress_ip}</div>` : '';
    const offPill = off ? ' <span class="pill off">已禁用</span>' : '';
    const rowStyle = off ? ' style="opacity:.45;"'
                         : (cur ? ' style="background:#123329;"' : '');
    // 当前固定出口的按钮改成「取消固定」，否则用户只能切到别的节点，
    // 没法回到「任意」。
    const actBtn = cur
      ? `<button class="sm" onclick="clearNode()">取消固定</button> `
      : `<button class="sm primary" ${off?'disabled':''} onclick="useNode('${n.host}')">设为出口</button> `;
    return `<tr${rowStyle}><td class="nname">${n.name}${cur?' <span class="pill on">当前</span>':''}${offPill}</td>`+
      `<td class="nhost">${n.host}${ipLine}</td><td data-l="端口">${n.port}</td>${lat}${bw}`+
      `<td class="nact">${actBtn}`+
      `<button class="sm" id="st-${n.host}" onclick="testNode('${n.host}')">测速</button> `+
      `<button class="sm" onclick="toggleNode('${n.host}', ${off?'false':'true'})">${off?'启用':'禁用'}</button></td></tr>`;
  });
  body.innerHTML = rows.join("") || '<tr><td colspan="6" class="muted">无节点</td></tr>';
  document.querySelectorAll("th.sortable").forEach(th=>{
    const on = th.dataset.key===SORT.key;
    th.classList.toggle("on", on);
    const a = th.querySelector(".arrow");
    if(a) a.textContent = on ? (SORT.dir>0?"▲":"▼") : "";
  });
}
function sortNodes(key){
  if(SORT.key===key) SORT.dir = -SORT.dir;
  else { SORT.key = key; SORT.dir = 1; }
  renderNodeRows();
}
function updateNodeCount(){
  const off = NODE_DATA.filter(n=>n.disabled).length;
  $("nodeCount").textContent = "("+NODE_DATA.length+" 个"+(off?("，禁用 "+off):"")+")";
}
async function toggleNode(host, disabled){
  $("probeMsg").textContent = (disabled?"禁用 ":"启用 ")+host+" …";
  const r = await fetch("/api/nodes/disable",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({host:host, disabled:disabled})});
  const d = await r.json();
  if(d.error){ $("probeMsg").textContent = "失败："+d.error; return; }
  const n = NODE_DATA.find(x=>x.host===host);
  if(n) n.disabled = disabled;
  renderNodeRows(); updateNodeCount();
  $("probeMsg").textContent = (disabled?"已禁用 ":"已启用 ")+host+"（订阅同步生效）";
}
async function loadNodes(probe, egress){
  const btn = $("probeBtn"), ebtn = $("egressBtn"), body = $("nodeBody");
  if(probe){ btn.disabled = true; btn.textContent = "探测中…";
    $("probeMsg").textContent = "并发 TCP 探测中（16 线程，4s 超时）…"; }
  if(egress){ ebtn.disabled = true; ebtn.textContent = "探测中…";
    $("probeMsg").textContent = "逐节点实测出口 IP（16 并发，约 30-60 秒）…"; }
  const qs = (probe?"?probe=1":"") + (egress?(probe?"&":"?")+"egress=1":"");
  try{
    // 探测类请求本身就要 30-60 秒，超时给宽一点；纯列表 30 秒
    const r = await timeoutFetch("/api/nodes"+qs, null, (probe||egress)?150000:30000);
    const d = await r.json();
    if(d.error){ body.innerHTML = '<tr><td colspan="6" class="muted">加载失败：'+d.error+'</td></tr>'; return; }
    NODE_DATA = d.nodes||[]; NODE_PROBE = !!probe;
    renderNodeRows();
    updateNodeCount();
    if(probe){
      const ok = NODE_DATA.filter(n=>n.ok).length;
      $("probeMsg").textContent = "可达 "+ok+"/"+NODE_DATA.length;
    }
    if(egress){
      const got = NODE_DATA.filter(n=>n.egress_ip).length;
      $("probeMsg").textContent = "出口 IP 已探测 "+got+"/"+NODE_DATA.length;
    }
  }catch(e){
    body.innerHTML = '<tr><td colspan="6" class="muted">加载失败：'+e+'</td></tr>';
  }finally{
    if(probe){ btn.disabled = false; btn.textContent = "测试全部节点延迟"; }
    if(egress){ ebtn.disabled = false; ebtn.textContent = "探测出口 IP"; }
  }
}
$("probeBtn").onclick = () => loadNodes(true);
$("egressBtn").onclick = () => loadNodes(false, true);
let CURRENT_NODE = "";
async function useNode(host){
  $("probeMsg").textContent = "切换出口到 "+host+" …";
  const r = await fetch("/api/start",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({node:host})});
  const d = await r.json();
  $("probeMsg").textContent = d.error ? ("失败："+d.error) : ("出口已固定到 "+host);
  userPicked = false; await loadState(); await loadNodes(false);
}
async function clearNode(){
  // 取消固定出口：回到「任意」，不再钉死某个节点。
  $("probeMsg").textContent = "取消固定出口，恢复任意 …";
  const r = await fetch("/api/start",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({country:""})});
  const d = await r.json();
  $("probeMsg").textContent = d.error ? ("失败："+d.error) : "已取消固定出口，恢复任意";
  $("country").value = "";
  userPicked = false; await loadState(); await loadNodes(false);
}
async function testNode(host){
  const btn = $("st-"+host); const bw = $("bw-"+host);
  btn.disabled = true; bw.className="muted"; bw.style.color=""; bw.textContent="测速中…";
  const r = await fetch("/api/speedtest",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({node:host})});
  const d = await r.json(); btn.disabled = false;
  if(d.error){ bw.className="pill off"; bw.textContent = "失败"; $("probeMsg").textContent = d.error; }
  else {
    const cls = d.mbps>=15 ? "pill on" : (d.mbps>=5 ? "" : "pill off");
    bw.className = cls; bw.style.color = d.mbps>=15||d.mbps<5 ? "" : "#d29922";
    bw.textContent = d.mbps+" Mbps";
    const row = NODE_DATA.find(n=>n.host===host);
    if(row){ row.mbps = d.mbps; }
  }
}

let AUTHED = false, userPicked = false;
// 添加账号卡片：没账号时自动展开；用户手动开/收过之后就不再自动跟随。
// 旧逻辑写成「有账号 → 永久 display:none」，等于把加第二个账号的入口藏死了。
let ADD_PINNED = false;
function setAddOpen(v, auto){
  const card = $("loginCard");
  card.style.display = v ? "block" : "none";
  $("addToggle").textContent = v ? "收起" : "+ 添加账号";
  $("addToggle").className = v ? "sm" : "primary sm";
  // 卡片在账号池下面，账号多的时候它在折叠线之外，手动展开要滚过去
  if(v && !auto) card.scrollIntoView({block:"nearest", behavior:"smooth"});
  if(!auto) ADD_PINNED = true;
}
// 后端在取不到外网时（拿 Mozilla 节点表 / 查配额）会卡住，请求不设超时
// 前端就永远停在「加载中…」，看起来像面板坏了
function timeoutFetch(url, opts, ms){
  const c = new AbortController(), t = setTimeout(()=>c.abort(), ms||15000);
  return fetch(url, Object.assign({}, opts||{}, {signal:c.signal}))
    .then(r => { if(r.status === 401 && !String(url).includes("/api/panel/")) location.reload(); return r; })
    .finally(()=>clearTimeout(t));
}
async function loadState(){
  const r = await timeoutFetch("/api/state"); const s = await r.json();
  AUTHED = !!s.authed;
  if(!ADD_PINNED) setAddOpen(!AUTHED, true);
  $("state").className = "pill "+(s.running?"on":"off");
  $("state").textContent = s.running ? "运行中" : (AUTHED ? "未运行" : "未登录");
  $("startBtn").disabled = !AUTHED; $("stopBtn").disabled = !s.running;
  $("startBtn").textContent = s.running ? "切换/重启" : "启动";
  $("testBtn").disabled = !AUTHED;
  const shownHost = (s.host==="0.0.0.0" || s.host==="::") ? location.hostname : s.host;
  $("httpAddr").textContent = shownHost+":"+s.http_port;
  $("socksAddr").textContent = shownHost+":"+s.socks_port;
  $("httpPortTxt").textContent = s.http_port;
  $("socksPortTxt").textContent = s.socks_port;
  // 输入框正在编辑时不要被 5s 轮询刷回旧值
  const ae = document.activeElement;
  if (ae !== $("httpPort")) $("httpPort").value = s.http_port;
  if (ae !== $("socksPort")) $("socksPort").value = s.socks_port;
  // 订阅域名优先用 config.json 的 sub_url：面板走 Access 时客户端拿不到
  // /clash.yaml，必须把链接指到公开域名。
  const SUB_BASE = (s.sub_url || location.origin).replace(/\/$/, "");
  $("subUrl").textContent = SUB_BASE + "/clash.yaml";
  $("provUrl").textContent = SUB_BASE + "/clash.yaml?provider=1";
  const _localHosts = ["127.0.0.1","localhost","::1","0.0.0.0"];
  const _sw = $("subWarn");
  if(s.sub_url){
    // 订阅域名已经在 config.json 里指定，面板从哪打开都不影响链接，警告没意义
    _sw.style.display = "none";
  } else if(_localHosts.includes(location.hostname)){
    _sw.style.display = "";
    _sw.textContent = "当前通过本机地址访问：订阅里的 server 会是 127.0.0.1，跨机不可用。请改用预览域名/公网地址打开面板后再复制订阅（才会生成国家节点）。";
  } else if(location.protocol === "http:"){
    _sw.style.display = "";
    _sw.textContent = "当前通过明文 HTTP 访问：订阅只会包含本地 http/socks 入口，不含国家节点。国家节点需要 443 上的 TLS 反代（并转发 X-Forwarded-Proto: https），或在 config.json 设置 sub_server 后重启面板。";
  } else { _sw.style.display = "none"; }
  CURRENT_NODE = s.node || "";
  $("anyBtn").style.display = s.node ? "" : "none";
  let egress;
  if (s.node) egress = "出口：固定节点 "+s.node+(s.egress_country?(" ("+s.egress_country+")"):"");
  else if (s.egress_country) egress = "出口：任意 · 最近 "+s.egress_country;
  else egress = s.running ? ("出口："+(s.country||"任意")) : "";
  $("listen").textContent = s.running ? egress : "";
  $("strategy").value = s.strategy || "round-robin";
  $("forceIpv4").checked = !!s.force_ipv4_egress;
  $("spoofUa").checked = !!s.runtime_user_agent;
  $("acctCount").textContent = "("+(s.account_count||0)+" 个)";
  if(s.version){ $("verNow").textContent = "v"+s.version; $("verNow").className = "pill on"; }
  if(!userPicked && s.running && s.country){ $("country").value = s.country; updateNodeWarn(); }
}
// 运行管理页顶部的额度概览：和账号池共用 /api/accounts 的数据，不额外发请求
function renderQuota(d){
  const accts = (d && d.accounts) || [];
  const okN = accts.filter(a=>a.ok).length, n = accts.length;
  const bar = $("qBar");
  const head = n ? ("账号 "+n+" 个 · 可用 "+okN+" 个") : "账号池为空";
  if(!n){
    $("qUsed").textContent = "—"; $("qPct").textContent = "";
    bar.style.width = "0%"; $("qSub").style.color = ""; $("qSub").textContent = head;
    return;
  }
  // 与「总剩余」同一套口径：优先用后端对齐后的 display_used_bytes
  // （Firefox 基线 + 其后本地新增），取不到时按 Firefox 值 / 本地计量兜底
  const ffUsed = d.total_used_bytes, localUsed = d.local_used_bytes || 0;
  const used = (d.display_used_bytes != null) ? d.display_used_bytes
    : ((ffUsed != null && ffUsed > 0) ? ffUsed : (localUsed > 0 ? localUsed : ffUsed));
  const max = d.total_max_bytes, rem = d.total_remaining_bytes;
  let pct = 0, txt = "部分未知", sub = head;
  if(d.unlimited){
    txt = "不限量"; pct = 0; sub = head + " · 该池不计额度";
  } else if(used != null && max){
    pct = Math.max(0, Math.min(100, 100*used/max));
    txt = "已用 "+fmt(used)+" / "+fmt(max);
    sub = head + " · 剩余 "+fmt(Math.max(0, max-used));
  } else if(max){
    if(rem != null) pct = Math.max(0, Math.min(100, 100*(max-rem)/max));
    txt = "月度 "+fmt(max)+(rem!=null ? (" · 已用 "+fmt(max-rem)) : " · 用量待取");
    sub = head + (rem!=null ? (" · 剩余 "+fmt(rem)) : " · 点「刷新额度」重取");
  } else {
    sub = head + " · 额度信息取不到（账户异常或网络不通）";
  }
  $("qUsed").textContent = txt;
  $("qPct").textContent = (max && !d.unlimited) ? (pct.toFixed(1)+"%") : "";
  bar.style.width = pct.toFixed(1)+"%";
  // 用超 90% 变色，别等跑干了才发现
  bar.style.background = pct >= 90 ? "#da3633" : (pct >= 70 ? "#d29922" : "#2ea043");
  $("qSub").textContent = sub;
}
let SELECTED = new Set();
let ACCT_TOTAL = 0;
function onSel(i, on){ if(on) SELECTED.add(i); else SELECTED.delete(i); updateSelUI(); }
function updateSelUI(){
  const n = SELECTED.size;
  const b = $("exportBtn");
  if(b){ b.disabled = n===0; b.textContent = n? ("导出选中 ("+n+") ▾") : "导出选中 ▾"; }
  const all = $("selAll");
  if(all){ all.checked = n>0 && n===ACCT_TOTAL; all.indeterminate = n>0 && n<ACCT_TOTAL; }
}
function selectAll(on){
  SELECTED = on ? new Set(Array.from({length:ACCT_TOTAL},(_,i)=>i)) : new Set();
  document.querySelectorAll(".acctChk").forEach(cb=>{ cb.checked = SELECTED.has(+cb.dataset.i); });
  updateSelUI();
}
$("selAll").onchange = () => selectAll($("selAll").checked);
$("selAllBtn").onclick = () => selectAll(SELECTED.size !== ACCT_TOTAL);
$("exportBtn").onclick = (e) => {
  e.stopPropagation();
  if($("exportBtn").disabled) return;
  $("exportDd").classList.toggle("open");
};
document.addEventListener("click", (e) => {
  if(!e.target.closest("#exportDd")) $("exportDd").classList.remove("open");
});
function flash(msg){
  const el = $("flash");
  el.textContent = msg; el.classList.add("show");
  clearTimeout(flash._t);
  flash._t = setTimeout(()=>el.classList.remove("show"), 1800);
}
async function copyText(text){
  try{
    if(navigator.clipboard && window.isSecureContext){
      await navigator.clipboard.writeText(text); return true;
    }
  }catch(e){}
  try{
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position="fixed"; ta.style.opacity="0";
    document.body.appendChild(ta); ta.select();
    const ok = document.execCommand("copy"); ta.remove(); return ok;
  }catch(e){ return false; }
}
$("exportMenu").querySelectorAll("button").forEach(btn => {
  btn.onclick = () => {
    if(btn.disabled) return;
    $("exportDd").classList.remove("open");
    doExport(btn.dataset.mode, btn.dataset.action || "file");
  };
});
async function doExport(mode, action){
  const idx = Array.from(SELECTED).sort((a,b)=>a-b);
  if(!idx.length){ alert("请先勾选账号"); return; }
  const r = await fetch("/api/accounts/export",{method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify({indices:idx, mode:mode})});
  const d = await r.json();
  if(d.error){ alert("导出失败："+d.error); return; }
  const text = JSON.stringify(d, null, 2);
  if(action === "copy"){
    const ok = await copyText(text);
    flash(ok ? ("已复制 "+idx.length+" 个账号") : "复制失败，请改用下载");
    return;
  }
  const blob = new Blob([text],{type:"application/json"});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "fxproxy-"+mode+"-"+new Date().toISOString().slice(0,10)+".json";
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(()=>URL.revokeObjectURL(a.href), 1000);
}
async function loadAccounts(){
  try{
    const r = await timeoutFetch("/api/accounts", null, 25000); const d = await r.json();
    const rows = (d.accounts||[]).map((a,i)=>{
      let st = a.disabled ? '<span class="pill off">已禁用</span>'
             : a.ok ? '<span class="pill on">可用</span>'
                    : (a.cooling ? '<span class="pill cool">冷却</span>'
                                 : '<span class="pill off">异常</span>');
      // 进度条按"剩余占比"画；只有额度已知才有意义
      const pct = (a.remaining_bytes!=null && a.max_bytes)
        ? Math.max(0,Math.min(100,100*a.remaining_bytes/a.max_bytes)) : 0;
      // 额度列：优先展示 已用 / 月度总额；剩余未知但有总额时显示 已用?/总额
      let rem;
      if(a.unlimited){ rem = "不限量"; }
      else if(a.used_bytes!=null && a.max_bytes){
        rem = "已用 "+fmt(a.used_bytes)+" / "+fmt(a.max_bytes);
      } else if(a.remaining_bytes!=null && a.max_bytes){
        rem = "剩 "+fmt(a.remaining_bytes)+" / "+fmt(a.max_bytes);
      } else if(a.max_bytes){
        rem = "月度 "+fmt(a.max_bytes)+" · 用量待取";
      } else { rem = (a.error||"—").slice(0,32); }
      // 本地计量：这条账号实际承载了多少转发字节（与官方额度分开显示）
      const lu = a.local_used_bytes||0;
      const localTxt = lu
        ? `<div class="muted" style="font-size:11px;margin-top:4px">本地 ${fmt(a.local_down_bytes||0)}↓ / ${fmt(a.local_up_bytes||0)}↑</div>`
        : "";
      // data-l 给窄屏用：表头隐藏后靠它显示字段名
      return `<tr><td class="sel" data-l="选择"><input type="checkbox" class="acctChk" data-i="${i}" ${SELECTED.has(i)?'checked':''}></td>`+
        `<td class="mail" colspan="2" data-l="#">#${i+1} ${a.email||'<span class="muted">—</span>'}</td>
        <td data-l="uid">${a.uid||"—"}</td><td data-l="状态">${st}</td>
        <td class="quota" data-l="已用 / 月度">${rem}<div class="bar"><i style="width:${pct}%"></i></div>${localTxt}</td>
        <td data-l="操作"><button class="sm ${a.disabled?'primary':''}" onclick="toggleAcct(${i}, ${a.disabled?'false':'true'})">${a.disabled?'启用':'禁用'}</button> <button class="danger sm" onclick="removeAcct(${i})">删除</button></td></tr>`;
    });
    $("acctBody").innerHTML = rows.join("") || '<tr><td colspan="7" class="muted">无账号</td></tr>';
    ACCT_TOTAL = (d.accounts||[]).length;
    SELECTED.forEach(i=>{ if(i>=ACCT_TOTAL) SELECTED.delete(i); });
    document.querySelectorAll(".acctChk").forEach(cb=>{
      cb.onchange = () => onSel(+cb.dataset.i, cb.checked);
    });
    updateSelUI();
    const remTxt = d.total_remaining_bytes!=null ? "剩 "+fmt(d.total_remaining_bytes) : null;
    // 已用：优先用后端对齐后的 display_used_bytes（Firefox 基线 + 其后本地新增）
    const localUsed = d.local_used_bytes||0;
    const ffUsed = d.total_used_bytes;
    const usedShown = (d.display_used_bytes!=null) ? d.display_used_bytes
      : ((ffUsed!=null && ffUsed>0) ? ffUsed : localUsed);
    $("totalRemain").textContent = d.unlimited ? "不限量"
      : ((usedShown!=null && d.total_max_bytes!=null)
         ? "已用 "+fmt(usedShown)+" / "+fmt(d.total_max_bytes)
         : (remTxt || (d.total_max_bytes!=null ? "月度 "+fmt(d.total_max_bytes)+" · 用量待取" : "部分未知")));
    renderQuota(d);
  }catch(e){
    $("acctBody").innerHTML = '<tr><td colspan="7" class="muted">加载失败</td></tr>';
    renderQuota(null);
  }
}
// 运行管理页的「刷新额度」：与账号池的按钮同一个后端接口
$("qRefresh").onclick = async () => {
  const b = $("qRefresh"); b.disabled = true; b.textContent = "刷新中…";
  try{ await fetch("/api/accounts/refresh",{method:"POST"}); await loadAccounts(); }
  finally{ b.disabled = false; b.textContent = "刷新额度"; }
};
$("loginMode").onchange = () => {
  const m = $("loginMode").value;
  $("rtFields").style.display = m === "token" ? "flex" : "none";
  $("pwFields").style.display = m === "password" ? "flex" : "none";
  $("stFields").style.display = m === "session" ? "flex" : "none";
  $("ckFields").style.display = m === "cookie" ? "block" : "none";
};
$("loginMode").onchange();
async function doLogin(body, btn){
  btn.disabled = true; $("loginMsg").textContent = "处理中，请稍候…";
  const r = await fetch("/api/login",{method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify(body)});
  const d = await r.json(); btn.disabled = false;
  let msg;
  if(d.error){ msg = "失败："+d.error; }
  else if(d.added!=null || d.updated!=null){
    const parts=[];
    if(d.added) parts.push("新增 "+d.added);
    if(d.updated) parts.push("更新 "+d.updated);
    if(d.skipped) parts.push("跳过 "+d.skipped);
    msg = "成功"+(parts.length?("（"+parts.join("，")+"）"):"")
        +"，现有 "+(d.account_count||1)+" 个账号";
  } else { msg = "成功，现有 "+(d.account_count||1)+" 个账号"; }
  $("loginMsg").textContent = msg;
  $("password").value = ""; $("sessionToken").value = ""; $("refreshToken").value = ""; $("cookieData").value = "";
  await loadServers(); await loadState(); await loadAccounts();
}
$("loginBtn").onclick = () => doLogin({ mode:$("loginMode").value,
    email:$("email").value, password:$("password").value,
    session_token:$("sessionToken").value, refresh_token:$("refreshToken").value,
    cookie:$("cookieData").value }, $("loginBtn"));
$("browserBtn").onclick = () => {
  $("loginMsg").textContent = "已请求打开浏览器，请在弹出的窗口里登录（或注册），完成后自动追加 …";
  doLogin({ mode:"browser" }, $("browserBtn"));
};
// 账号池右上角的入口：任何时候都能打开添加框，加完再收起
$("addToggle").onclick = () => setAddOpen($("loginCard").style.display === "none");
$("addClose").onclick = () => setAddOpen(false);
async function toggleAcct(i, disabled){
  const r = await fetch("/api/account/disable",{method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify({index:i, disabled:disabled})});
  const d = await r.json();
  if(d.error) alert("操作失败："+d.error);
  await loadAccounts(); await loadState();
}
async function removeAcct(i){
  if(!confirm("删除账号 #"+(i+1)+"？该操作立即生效。")) return;
  const r = await fetch("/api/account/remove",{method:"POST",
    headers:{"Content-Type":"application/json"}, body:JSON.stringify({index:i})});
  const d = await r.json();
  if(d.error) alert("删除失败："+d.error);
  await loadState(); await loadAccounts();
}
$("strategyBtn").onclick = async () => {
  const r = await fetch("/api/strategy",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({strategy:$("strategy").value})});
  const d = await r.json();
  if(d.error) alert("切换失败："+d.error);
  await loadState();
};
$("refreshQuotaBtn").onclick = async () => {
  $("refreshQuotaBtn").disabled = true;
  await fetch("/api/accounts/refresh",{method:"POST"});
  await loadAccounts(); $("refreshQuotaBtn").disabled = false;
};
$("forceIpv4").onchange = async () => {
  const r = await fetch("/api/force-ipv4",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({enabled:$("forceIpv4").checked})});
  const d = await r.json();
  if(d.error) alert("设置失败："+d.error);
  await loadState();
};
$("spoofUa").onchange = async () => {
  const r = await fetch("/api/runtime-ua",{method:"POST",
    headers:{"Content-Type":"application/json"},
    body:JSON.stringify({enabled:$("spoofUa").checked})});
  const d = await r.json();
  if(d.error) alert("设置失败："+d.error);
  await loadState();
};
$("country").onchange = () => { userPicked = true; updateNodeWarn(); };
$("startBtn").onclick = async () => {
  $("startBtn").disabled=true; $("startBtn").textContent="启动中…";
  const r = await fetch("/api/start",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({country:$("country").value})});
  const d = await r.json();
  if(d.error) alert("启动失败："+d.error);
  userPicked = false; await loadState();
};
$("stopBtn").onclick = async () => { await fetch("/api/stop",{method:"POST"}); await loadState(); };
$("anyBtn").onclick = clearNode;
$("portBtn").onclick = async () => {
  const btn = $("portBtn"), msg = $("portMsg");
  btn.disabled = true; msg.style.color = ""; msg.textContent = "应用中…";
  try{
    const r = await fetch("/api/ports",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({http_port:$("httpPort").value.trim(),
                           socks_port:$("socksPort").value.trim()})});
    const d = await r.json();
    if (d.error){ msg.style.color = "#f85149"; msg.textContent = d.error; }
    else if (d.unchanged){ msg.style.color = ""; msg.textContent = "端口没变"; }
    else {
      msg.style.color = "#3fb950";
      msg.textContent = "已切到 HTTP "+d.http_port+" / SOCKS5 "+d.socks_port+
        (d.restarted ? "，代理已重启" : (d.stopped ? "，代理保持停止" : "")) +
        "；订阅地址已同步";
      await loadState(); loadNodes(false);
    }
  }catch(e){ msg.style.color = "#f85149"; msg.textContent = "请求失败："+e; }
  finally{ btn.disabled = false; }
};
/* ---------- 版本 / 一键更新 ---------- */
let VER = {latest:"", has_update:false, platform:""};
async function verInit(){
  try{
    const r = await fetch("/api/version"); const d = await r.json();
    VER.platform = d.platform_label || d.platform || "";
    if(d.update_proxy) $("ghProxy").value = d.update_proxy;
    $("verNow").textContent = "v"+d.current + (d.commit ? (" · "+d.commit) : "");
    const kind = (d.install && d.install.kind) || "unknown";
    if(kind === "unknown"){
      $("verMsg").textContent = "当前是 pip 装进 site-packages 的形态，面板没法就地替换代码；用安装脚本或发行包重装一次之后这个按钮才可用。";
      $("verUpdate").disabled = true;
    }else{
      $("verMsg").textContent = "平台 "+VER.platform+" · "+
        (kind==="git" ? "git 仓库" : "发行包")+" · "+d.install.root;
    }
  }catch(e){ $("verMsg").textContent = "读版本失败："+e; }
}
async function verCheck(){
  const btn=$("verCheck"), msg=$("verMsg"), up=$("verUpdate");
  btn.disabled=true; up.disabled=true; msg.style.color=""; msg.textContent="检查中…";
  try{
    const p = encodeURIComponent($("ghProxy").value.trim());
    const r = await fetch("/api/version?check=1&proxy="+p); const d = await r.json();
    if(d.error){ msg.style.color="#f85149"; msg.textContent=d.error; return; }
    VER.latest=d.latest; VER.has_update=!!d.has_update;
    if(d.has_update){
      $("verLatest").textContent = "→ 最新 v"+d.latest;
      msg.textContent = "发现新版 v"+d.latest+"（"+(d.asset?d.asset.name:"?")+"）";
      up.disabled=false;
    }else{
      $("verLatest").textContent = "已是最新";
      msg.textContent = "已是最新 v"+d.latest;
    }
  }catch(e){ msg.style.color="#f85149"; msg.textContent="检查失败："+e; }
  finally{ btn.disabled=false; }
}
async function verPoll(n){
  const log=$("verLog"), msg=$("verMsg");
  if(n > 150){ msg.style.color="#f85149"; msg.textContent="等太久了，手动刷新页面看状态（日志见 .run/update.log）"; return; }
  try{
    const r = await fetch("/api/update/status",{cache:"no-store"}); const d = await r.json();
    if(d.log && d.log.length){ log.textContent = d.log.join("\n"); log.scrollTop = log.scrollHeight; }
    if(d.state === "ok"){
      msg.style.color="#3fb950"; msg.textContent="已升级到 v"+d.to+"，刷新中…";
      setTimeout(()=>location.reload(), 1500); return;
    }
    if(d.state === "fail"){
      msg.style.color="#f85149"; msg.textContent="升级失败："+d.message;
      $("verCheck").disabled=false; return;
    }
  }catch(e){ msg.style.color="#d29922"; msg.textContent="面板重启中…（等待重连）"; }
  setTimeout(()=>verPoll(n+1), 1200);
}
$("verCheck").onclick = verCheck;
$("verUpdate").onclick = async () => {
  if(!VER.has_update) return;
  if(!confirm("确认升级到 v"+VER.latest+"？\n\n流程：下载制品 → 停服务 → 覆盖代码 → 重装依赖 → 重启。\n面板会断开 10~30 秒，config.json 和 .venv 不动。")) return;
  const up=$("verUpdate"), msg=$("verMsg");
  up.disabled=true; $("verCheck").disabled=true;
  msg.style.color=""; msg.textContent="下载制品并准备升级…";
  try{
    const r = await fetch("/api/update",{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({confirm:true, proxy:$("ghProxy").value.trim()})});
    const d = await r.json();
    if(d.error){
      msg.style.color="#f85149"; msg.textContent="升级失败："+d.error;
      up.disabled=false; $("verCheck").disabled=false; return;
    }
    if(d.up_to_date){ msg.textContent="已经是最新 v"+d.latest; $("verCheck").disabled=false; return; }
    $("verLog").style.display="block";
    msg.style.color="#d29922";
    msg.textContent="已开始：v"+d.from+" → v"+d.to+"（"+d.asset+"）";
    verPoll(0);
  }catch(e){
    msg.style.color="#f85149"; msg.textContent="升级失败："+e;
    up.disabled=false; $("verCheck").disabled=false;
  }
};
$("copyCfgBtn").onclick = async () => {
  const r = await fetch("/api/config"); const d = await r.json();
  if(d.error){ $("copyMsg").textContent = "失败："+d.error; return; }
  try {
    await navigator.clipboard.writeText(d.config);
    $("copyMsg").textContent = "已复制到剪贴板✓";
  } catch(e) {
    const ta = document.createElement("textarea");
    ta.value = d.config; document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); $("copyMsg").textContent = "已复制到剪贴板✓"; }
    catch(_) { $("copyMsg").textContent = "复制失败，请手动选中："+d.config; }
    ta.remove();
  }
};
// 复制成功后把图标换成对勾 1.2 秒，手机上不靠底部那行文案也知道成了
function flashOk(btn){
  const old = btn.innerHTML;
  btn.innerHTML = '<svg viewBox="0 0 16 16" width="15" height="15" fill="none" stroke="#3fb950"'
    + ' stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 8.6l3.3 3.3L13.5 4"/></svg>';
  btn.classList.add("done");
  setTimeout(()=>{ btn.innerHTML = old; btn.classList.remove("done"); }, 1200);
}
async function copyText(text){
  try { await navigator.clipboard.writeText(text); return true; }
  catch(e){
    const ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    let ok = false;
    try { ok = document.execCommand("copy"); } catch(_) {}
    ta.remove(); return ok;
  }
}
$("copySubBtn").onclick = async (e) => {
  const btn = e.currentTarget, u = $("subUrl").textContent;
  if(await copyText(u)){ flashOk(btn); $("copyMsg").textContent = "订阅地址已复制✓"; }
  else { $("copyMsg").textContent = "订阅地址：" + u; }
};
$("copyProvBtn").onclick = async (e) => {
  const btn = e.currentTarget, u = $("provUrl").textContent;
  if(await copyText(u)){ flashOk(btn); $("copyMsg").textContent = "provider 地址已复制✓"; }
  else { $("copyMsg").textContent = "provider 地址：" + u; }
};
$("testBtn").onclick = async () => {
  $("egress").textContent="测试中…";
  const r = await fetch("/api/egress"); const d = await r.json();
  $("egress").textContent = d.ip ? ("当前出口 IP："+d.ip) : ("测试失败："+(d.error||"")); };
// 面板登录 / 改密
$("logoutBtn").onclick = async () => {
  try { await fetch("/api/panel/logout", {method:"POST"}); } catch(e) {}
  location.reload();
};
function openPwd(){
  $("pwdOld").value = ""; $("pwdNew").value = ""; $("pwdNew2").value = "";
  $("pwdMsg").textContent = ""; $("pwdMask").style.display = "flex";
  setTimeout(()=>$("pwdOld").focus(), 30);
}
function closePwd(){ $("pwdMask").style.display = "none"; }
$("pwdBtn").onclick = openPwd;
$("pwdCancel").onclick = closePwd;
$("pwdMask").onclick = (e) => { if(e.target === $("pwdMask")) closePwd(); };
$("pwdSave").onclick = async () => {
  const oldPw = $("pwdOld").value, nw = $("pwdNew").value, nw2 = $("pwdNew2").value;
  if(!nw){ $("pwdMsg").textContent = "新密码不能为空"; return; }
  if(nw !== nw2){ $("pwdMsg").textContent = "两次输入的新密码不一致"; return; }
  const btn = $("pwdSave"); btn.disabled = true; $("pwdMsg").textContent = "";
  try{
    const r = await fetch("/api/panel/password", {
      method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({old: oldPw, new: nw}),
    });
    const d = await r.json().catch(()=>({}));
    if(r.status === 401){ location.reload(); return; }
    if(r.ok && d.ok){ closePwd(); flash("密码已更新"); return; }
    $("pwdMsg").textContent = d.error || "修改失败";
  }catch(e){ $("pwdMsg").textContent = "网络错误，请重试"; }
  btn.disabled = false;
};
(async()=>{ switchTab((location.hash||"#run").slice(1), true);
  await loadServers(); loadNodes(false); await loadState(); await loadAccounts();
  verInit();
  setInterval(loadAccounts, 15000); setInterval(loadState, 5000);
  setInterval(loadServers, 60000); })();
</script>
</body>
</html>"""


_PANEL_DEFAULT_PASSWORD = "admin"
_PANEL_COOKIE = "fxproxy_panel"
_PANEL_SESSION_TTL = 7 * 24 * 3600
_PANEL_PBKDF2_ROUNDS = 200_000

# 面板鉴权放行的路径：登录/鉴权状态、版本（一键更新的健康检查在重启后
# 无 cookie 时也要能读）、订阅与代理数据面（客户端不会带面板 cookie）、
# 以及只读的节点/国家/状态查询（外部集成与监控无需登录，Mozilla 服务器
# 列表本身是公开数据）。账号、配置、启停、测速、更新等管理操作仍需登录。
_PANEL_PUBLIC_PATHS = frozenset({
    "/api/panel/login", "/api/panel/auth", "/api/version",
    "/api/state", "/api/servers", "/api/nodes",
    "/clash.yaml", "/sub", "/ws-echo", "/favicon.ico",
})
_PANEL_PUBLIC_PREFIXES = ("/vless",)


def _panel_hash(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex),
        _PANEL_PBKDF2_ROUNDS).hex()


LOGIN_PAGE = r"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>fxproxy 面板登录</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
         background:#0d1117; color:#e6edf3;
         font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,"Helvetica Neue",Arial,"PingFang SC","Microsoft YaHei",sans-serif; }
  .box { width:100%; max-width:360px; padding:28px; background:#161b22;
         border:1px solid #30363d; border-radius:12px; box-shadow:0 8px 30px rgba(0,0,0,.4); }
  h1 { margin:0 0 4px; font-size:18px; }
  .sub { color:#8b949e; font-size:12px; margin-bottom:20px; }
  label { display:block; color:#8b949e; font-size:12px; margin:0 0 6px; }
  input { width:100%; padding:10px 12px; background:#0d1117; color:#e6edf3;
          border:1px solid #30363d; border-radius:8px; font-size:14px; outline:none; }
  input:focus { border-color:#58a6ff; }
  button { width:100%; margin-top:16px; padding:10px 12px; background:#238636; color:#fff;
           border:1px solid #2ea043; border-radius:8px; font-size:14px; font-weight:600; cursor:pointer; }
  button:disabled { opacity:.6; cursor:default; }
  .msg { min-height:18px; margin-top:12px; font-size:12px; color:#f85149; }
  .hint { margin-top:14px; font-size:12px; color:#8b949e; }
  code { color:#e6edf3; background:#0d1117; padding:1px 5px; border-radius:4px; }
</style></head>
<body>
<form class="box" id="f">
  <h1>fxproxy 控制面板</h1>
  <div class="sub">请输入面板密码</div>
  <label for="pw">密码</label>
  <input id="pw" type="password" autocomplete="current-password" autofocus>
  <button id="btn" type="submit">登录</button>
  <div class="msg" id="msg"></div>
  <div class="hint" id="hint" style="display:none">首次使用默认密码：<code>admin</code>，登录后可在面板内修改。</div>
</form>
<script>
const $ = id => document.getElementById(id);
(async () => {
  try {
    const r = await fetch("/api/panel/auth");
    const d = await r.json();
    if (d.authed) { location.replace("/"); return; }
    if (d.default_password) $("hint").style.display = "";
  } catch (e) {}
})();
$("f").onsubmit = async (e) => {
  e.preventDefault();
  const pw = $("pw").value;
  if (!pw) { $("msg").textContent = "请输入密码"; return; }
  $("btn").disabled = true; $("msg").textContent = "";
  try {
    const r = await fetch("/api/panel/login", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({password: pw}),
    });
    const d = await r.json().catch(() => ({}));
    if (r.ok && d.ok) { location.replace("/"); return; }
    $("msg").textContent = d.error || "登录失败";
  } catch (err) {
    $("msg").textContent = "网络错误，请重试";
  }
  $("btn").disabled = false;
};
</script>
</body></html>"""


def panel_auth_middleware(panel):
    """拦截面板页面与 API，未登录时给登录页 / 401。"""
    @web.middleware
    async def _auth(request, handler):
        path = request.path
        if path in _PANEL_PUBLIC_PATHS or path.startswith(_PANEL_PUBLIC_PREFIXES):
            return await handler(request)
        if panel._panel_authed(request):
            return await handler(request)
        if path.startswith("/api/"):
            return web.json_response(
                {"error": "未登录", "login_required": True}, status=401)
        return web.Response(text=LOGIN_PAGE, content_type="text/html")
    return _auth


_NODES_CACHE: dict = {"at": 0.0, "nodes": None}


class Panel:
    def __init__(self, config_path=None, web_host="127.0.0.1", web_port=8765):
        self.config_path = config_path
        self.cfg = cfgmod.load(config_path)
        # 当前代码的 git 提交（非 git 安装时为空），面板显示版本时一并给出，
        # 这样即使版本号没变也能确认实际跑的是哪一版。
        self._commit = self._read_commit()
        # 控制面 UA 必须在建池（创建 requests.Session）之前设置好
        set_default_user_agent(self.cfg.get("runtime_user_agent", ""))
        self.pool = self._make_pool()
        self.srv = None
        self._st_srv = None
        self._st_lock = asyncio.Lock()
        self._bench = None
        self._preconn = None
        # 面板自身监听端口：改代理端口时要把面板端口排除掉，否则自己把自己顶掉
        self.web_host = web_host
        self.web_port = int(web_port or 8765)
        # 一键更新：请求级标记只覆盖「下载 + 生成脚本 + spawn」这段时间；
        # spawn 返回后立即复位，避免脚本重启失败时旧进程永远 409。
        # 脚本自身的存活由 _update_pid + TTL 兜底，脚本退出（成功被替换或
        # 失败）后自动放开，允许重试。
        self._updating = False
        self._update_pid: int | None = None
        self._update_until = 0.0
        # 本地流量计量：Firefox 的免费账号不会通过 API 扣减额度（x-quota
        # 始终返回满额），所以用量只能自己按 vless 转发字节数累计。持久化
        # 到配置同目录的 traffic.json，重启不清零。
        self._traffic = self._load_traffic()
        self._traffic_flush_at = 0.0

    @staticmethod
    def _read_commit() -> str:
        """短 git 提交号；非 git 安装或命令不可用时返回空串。"""
        try:
            import subprocess
            root = Path(__file__).resolve().parents[1]
            r = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                capture_output=True, text=True, timeout=2,
            )
            return r.stdout.strip() if r.returncode == 0 else ""
        except Exception:
            return ""

    # ---- 面板登录 -----------------------------------------------------
    def _panel_save(self):
        try:
            cfgmod.save(self.cfg, self.config_path)
        except Exception:
            pass

    def _panel_default_password(self) -> bool:
        """还没改过密码（没有哈希）时为 True，默认密码 admin。"""
        return not (self.cfg.get("panel_password_hash") or "").strip()

    def _panel_verify_password(self, password: str) -> bool:
        if not isinstance(password, str):
            return False
        stored = (self.cfg.get("panel_password_hash") or "").strip()
        if not stored:
            return hmac.compare_digest(password, _PANEL_DEFAULT_PASSWORD)
        salt = (self.cfg.get("panel_password_salt") or "").strip()
        if not salt:
            return False
        try:
            calc = _panel_hash(password, salt)
        except (ValueError, TypeError):
            return False
        return hmac.compare_digest(calc, stored)

    def _panel_set_password(self, password: str):
        salt = secrets.token_hex(16)
        self.cfg["panel_password_salt"] = salt
        self.cfg["panel_password_hash"] = _panel_hash(password, salt)
        self._panel_save()

    def _panel_secret(self) -> str:
        s = (self.cfg.get("panel_secret") or "").strip()
        if not s:
            s = secrets.token_hex(32)
            self.cfg["panel_secret"] = s
            self._panel_save()
        return s

    def _panel_cookie_value(self) -> str:
        exp = str(int(time.time()) + _PANEL_SESSION_TTL)
        sig = hmac.new(self._panel_secret().encode(), exp.encode(),
                       hashlib.sha256).hexdigest()
        return f"{exp}.{sig}"

    def _panel_authed(self, req) -> bool:
        val = req.cookies.get(_PANEL_COOKIE) or ""
        if "." not in val:
            return False
        exp_s, sig = val.split(".", 1)
        if not exp_s.isdigit():
            return False
        expected = hmac.new(self._panel_secret().encode(), exp_s.encode(),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return False
        return int(exp_s) >= time.time()

    # ---- local traffic meter -----------------------------------------
    def _traffic_path(self) -> Path:
        base = Path(self.config_path) if self.config_path else cfgmod.DEFAULT_PATH
        return base.with_name("traffic.json")

    def _load_traffic(self) -> dict:
        try:
            d = json.loads(self._traffic_path().read_text())
            accts = d.get("accounts")
            if not isinstance(accts, dict):
                accts = {}
            clean = {}
            for k, v in accts.items():
                if isinstance(v, dict):
                    clean[str(k)] = {"up": int(v.get("up", 0)),
                                     "down": int(v.get("down", 0))}
            return {"up": int(d.get("up", 0)), "down": int(d.get("down", 0)),
                    "ff_seen": int(d.get("ff_seen", 0)),
                    "offset": int(d.get("offset", 0)),
                    "accounts": clean}
        except Exception:
            return {"up": 0, "down": 0, "ff_seen": 0, "offset": 0,
                    "accounts": {}}

    def _save_traffic(self):
        try:
            p = self._traffic_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self._traffic))
            tmp.replace(p)
        except Exception:
            pass

    @staticmethod
    def _acct_key(gc) -> str:
        """Stable per-account key for local traffic attribution.

        Hashes the refresh_token so traffic.json doesn't store raw credentials;
        the panel derives the same key for each client when rendering rows."""
        import hashlib
        tok = getattr(gc, "refresh_token", "") if gc is not None else ""
        return hashlib.sha1(tok.encode()).hexdigest()[:16] if tok else ""

    def _add_traffic(self, up: int, down: int, gc=None):
        if not up and not down:
            return
        self._traffic["up"] += int(up)
        self._traffic["down"] += int(down)
        key = self._acct_key(gc) if gc is not None else ""
        if key:
            accts = self._traffic.setdefault("accounts", {})
            slot = accts.get(key)
            if slot is None:
                slot = accts[key] = {"up": 0, "down": 0}
            slot["up"] += int(up)
            slot["down"] += int(down)
        now = time.monotonic()
        # 节流落盘：最多每 10 秒写一次，避免每条连接都碰磁盘
        if now - self._traffic_flush_at >= 10:
            self._traffic_flush_at = now
            self._save_traffic()

    def _local_used(self) -> int:
        return int(self._traffic.get("up", 0)) + int(self._traffic.get("down", 0))

    def _apply_usage_baseline(self, ff_used) -> int:
        """把 Firefox 的权威用量与本地计量对齐，返回要展示的已用字节。

        对应「Firefox 刷新后要在新值基础上继续累加」：
          * Firefox 报了一个新值（与上次不同）→ 以它为基线，记
            ``offset = ff_used - local_now``，此后 display = local + offset，
            也就是「Firefox 值 + 它之后本地新增的流量」。
          * Firefox 值没变 → 继续 local + offset 平滑增长。
          * Firefox 为 0（免费账号不计量）→ 清掉基线，display = local。
          * 取不到（None，例如本次刷新失败）→ 保持既有基线，避免数字抖动。
        """
        local_now = self._local_used()
        if ff_used is None:
            if int(self._traffic.get("ff_seen", 0)) > 0:
                return local_now + int(self._traffic.get("offset", 0))
            return local_now
        ff_used = int(ff_used)
        if ff_used > 0:
            if ff_used != int(self._traffic.get("ff_seen", 0)):
                self._traffic["ff_seen"] = ff_used
                self._traffic["offset"] = ff_used - local_now
                self._save_traffic()
            return local_now + int(self._traffic.get("offset", 0))
        # Firefox 不计量：基线归零
        if int(self._traffic.get("ff_seen", 0)) or int(self._traffic.get("offset", 0)):
            self._traffic["ff_seen"] = 0
            self._traffic["offset"] = 0
            self._save_traffic()
        return local_now

    def _apply_pool_cfg(self, pool):
        """把配置里的禁用账号/账号国家绑定灌进新建的 TokenPool。"""
        if pool is None:
            return None
        pool.set_disabled(self.cfg.get("disabled_accounts"))
        cc = self.cfg.get("account_countries") or {}
        pool.countries = {str(k): str(v).strip().upper()
                          for k, v in cc.items() if k and v}
        return pool

    def _make_pool(self) -> TokenPool:
        tokens = self.cfg.get("refresh_tokens") or []
        if not tokens:
            return None
        pool = TokenPool(
            tokens,
            strategy=self.cfg.get("pool_strategy", "round-robin"),
            cooldown=self.cfg.get("cooldown_seconds", 300),
            quota_cache_ttl=self.cfg.get("quota_cache_ttl", 60),
        )
        return self._apply_pool_cfg(pool)

    def _persist(self):
        """Sync the live pool back into config and save."""
        if self.pool is not None:
            self.cfg["refresh_tokens"] = self.pool.tokens
            self.cfg["pool_strategy"] = self.pool.strategy
        return cfgmod.save(self.cfg, self.config_path)

    def _disabled_nodes(self) -> set:
        return {str(h) for h in (self.cfg.get("disabled_nodes") or []) if h}

    def _node_enabled(self, host) -> bool:
        return str(host) not in self._disabled_nodes()

    async def api_node_disable(self, req):
        """Enable/disable one node. Disabled nodes are dropped from the
        subscription, slug routing and the local proxy's node pool."""
        try:
            body = await req.json()
        except Exception:
            body = {}
        host = (body.get("host") or "").strip()
        if not host:
            return web.json_response({"error": "缺少 host"}, status=400)
        disabled = bool(body.get("disabled"))
        cur = [str(h) for h in (self.cfg.get("disabled_nodes") or [])]
        if disabled:
            if host not in cur:
                cur.append(host)
        else:
            cur = [h for h in cur if h != host]
        self.cfg["disabled_nodes"] = cur
        try:
            cfgmod.save(self.cfg, self.config_path)
        except Exception as e:
            return web.json_response({"error": str(e)})
        # 热应用：运行中的本地代理立即按新的禁用集合选节点
        newset = set(cur)
        for s in (self.srv, self._st_srv):
            if s is not None:
                try:
                    s.picker.exclude = newset
                except Exception:
                    pass
        return web.json_response({"ok": True, "host": host,
                                  "disabled": disabled,
                                  "disabled_count": len(cur)})

    # ---- handlers ----
    async def index(self, req):
        return web.Response(text=PAGE, content_type="text/html")

    # ---- 面板登录 / 改密 ----
    async def api_panel_auth(self, req):
        return web.json_response({
            "authed": self._panel_authed(req),
            "default_password": self._panel_default_password(),
        })

    async def api_panel_login(self, req):
        try:
            body = await req.json()
        except Exception:
            body = {}
        password = body.get("password")
        if not self._panel_verify_password(password if isinstance(password, str) else ""):
            await asyncio.sleep(0.3)  # 轻微延迟，拖慢暴力尝试
            return web.json_response({"error": "密码错误"}, status=401)
        resp = web.json_response({
            "ok": True,
            "default_password": self._panel_default_password(),
        })
        resp.set_cookie(_PANEL_COOKIE, self._panel_cookie_value(),
                        max_age=_PANEL_SESSION_TTL, httponly=True,
                        samesite="Lax", path="/")
        return resp

    async def api_panel_logout(self, req):
        resp = web.json_response({"ok": True})
        resp.del_cookie(_PANEL_COOKIE, path="/")
        return resp

    async def api_panel_password(self, req):
        if not self._panel_authed(req):
            return web.json_response({"error": "未登录", "login_required": True},
                                     status=401)
        try:
            body = await req.json()
        except Exception:
            body = {}
        old = body.get("old") if isinstance(body.get("old"), str) else ""
        new = body.get("new") if isinstance(body.get("new"), str) else ""
        if not self._panel_verify_password(old):
            await asyncio.sleep(0.2)
            return web.json_response({"error": "原密码不正确"}, status=400)
        if not new.strip():
            return web.json_response({"error": "新密码不能为空"}, status=400)
        # 允许新密码与原密码一致（按需求不强制不同）
        self._panel_set_password(new)
        return web.json_response({"ok": True})

    def _egress_country(self) -> str:
        """Chinese country label of the node that last carried traffic."""
        if self.srv is None:
            return ""
        host = getattr(self.srv.picker, "last_host", None)
        if not host:
            return ""
        from . import geo
        code = self.srv.picker.country_of(host)
        if not code:
            return ""
        return geo.label(code)[0]

    async def api_state(self, req):
        running = self.srv is not None
        return web.json_response({
            "authed": self.pool is not None and len(self.pool.clients) > 0,
            "running": running,
            "account_count": (len(self.pool.clients) if self.pool else 0),
            "strategy": (self.pool.strategy if self.pool else
                         self.cfg.get("pool_strategy", "round-robin")),
            "country": (self.srv.picker.country if running else self.cfg.get("country") or ""),
            "node": (getattr(self.srv.picker, "node", None) or "" if running else ""),
            "egress_country": (self._egress_country() if running else ""),
            "host": self.cfg.get("host", "127.0.0.1"),
            "http_port": self.cfg.get("http_port", 8080),
            "socks_port": self.cfg.get("socks_port", 1080),
            "force_ipv4_egress": bool(self.cfg.get("force_ipv4_egress", False)),
            "runtime_user_agent": self.cfg.get("runtime_user_agent", ""),
            "web_port": self.web_port,
            # 面板自己的域名可能被 Cloudflare Access 挡着，客户端拉订阅时
            # 过不了邮箱验证；sub_url 用来把「复制订阅」指到公开的订阅域名。
            "sub_url": (self.cfg.get("sub_url") or "").strip().rstrip("/"),
            "version": _updater().VERSION,
            "platform": _updater().platform_tag(),
            # 升级脚本存活期间也算更新中：spawn 返回后 _updating 就复位了，
            # 只看它会让状态页在真正升级时显示"空闲"。
            "updating": self._update_busy(),
        })

    # ---- 版本 / 一键更新 ----
    def _upd_proxy(self, given: str | None = None) -> str | None:
        """GitHub 访问用的代理：请求里带的 > 配置里的 > 环境变量。"""
        for v in (given, self.cfg.get("update_proxy"),
                  os.environ.get("FXPROXY_UPDATE_PROXY")):
            s = (v or "").strip()
            if s:
                return s
        return None

    async def api_version(self, req):
        upd = _updater()
        plat = upd.platform_tag()
        inst = upd.detect_install()
        out = {
            "current": upd.VERSION,
            "commit": self._commit,
            "platform": plat,
            "platform_label": upd.platform_label(plat),
            "install": inst,
            "update_proxy": self.cfg.get("update_proxy", ""),
            "repo": upd.REPO,
            "doc_url": f"https://github.com/{upd.REPO}/releases",
        }
        if req.query.get("check") in ("1", "true", "yes"):
            proxy = self._upd_proxy(req.query.get("proxy"))
            try:
                rel = await upd.fetch_latest(proxy=proxy)
                asset = upd.pick_asset(rel["assets"], rel["tag"], plat)
                out.update({
                    "latest": rel["version"],
                    "tag": rel["tag"],
                    "has_update": upd.is_newer(rel["version"], upd.VERSION),
                    "asset": asset,
                    "notes": rel["notes"],
                    "html_url": rel["html_url"],
                    "checked_at": int(time.time()),
                })
                if asset is None:
                    names = ", ".join(a["name"] for a in rel["assets"]) or "无附件"
                    out["error"] = (f"{upd.platform_label(plat)} 制品不在 {rel['tag']} 里"
                                    f"（附件：{names}）")
            except Exception as e:  # 网络原因千奇百怪，别让面板 500
                out["error"] = f"检查失败：{e}"
        return web.json_response(out)

    _UPDATE_TTL = 600.0  # 升级脚本最长存活时间，超时后允许重试

    def _update_busy(self) -> bool:
        """是否已有更新在进行。

        请求级标记覆盖「下载 + 生成脚本 + spawn」；spawn 返回后改看升级脚本
        进程是否还活着。脚本退出（重启成功则本进程已被替换，失败则脚本已死）
        后自动放开，避免重启静默失败时旧进程永远返回 409。
        """
        if self._updating:
            return True
        pid = self._update_pid
        if not pid:
            return False
        if time.monotonic() >= self._update_until:
            self._update_pid = None
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            self._update_pid = None
            return False
        except PermissionError:
            return True
        except OSError:
            self._update_pid = None
            return False
        return True

    async def api_update(self, req):
        upd = _updater()
        if self._update_busy():
            return web.json_response({"error": "已有更新在进行，等它跑完"}, status=409)
        try:
            body = await req.json()
        except Exception:
            body = {}
        if not body.get("confirm"):
            return web.json_response({"error": "需要 confirm:true 才真正执行"}, status=400)

        inst = upd.detect_install()
        if inst["kind"] == "unknown":
            return web.json_response(
                {"error": "找不到可覆盖的源码目录（当前像是 pip 装进 site-packages）。"
                          "用 deploy/linux/install.sh 或发行包重装后再用面板更新。"},
                status=400)
        if not inst["writable"]:
            return web.json_response(
                {"error": f"目录不可写：{inst['root']}。用安装时那个用户（或 root）跑面板。"},
                status=400)
        dest = Path(inst["root"])

        # 面板里填的代理顺手存进配置，下次检查不用再填
        given = (body.get("proxy") or "").strip()
        if given and given != (self.cfg.get("update_proxy") or ""):
            self.cfg["update_proxy"] = given
            try:
                cfgmod.save(self.cfg, self.config_path)
            except Exception:
                pass
        proxy = self._upd_proxy(given)

        self._updating = True
        try:
            rel = await upd.fetch_latest(proxy=proxy)
            # 先比版本再挑制品：已是最新时不该因为「本平台没附件」报错
            if not upd.is_newer(rel["version"], upd.VERSION):
                return web.json_response({"ok": True, "up_to_date": True,
                                          "current": upd.VERSION,
                                          "latest": rel["version"]})
            asset = upd.pick_asset(rel["assets"], rel["tag"], upd.platform_tag())
            if asset is None:
                raise RuntimeError(
                    f"{rel['tag']} 里没有 {upd.platform_label()} 制品，"
                    f"可用：{', '.join(a['name'] for a in rel['assets']) or '无'}")
            cfg_path = Path(self.config_path) if self.config_path else cfgmod.DEFAULT_PATH
            info = await upd.run_update(
                dest, cfg_path, rel["tag"], asset, proxy=proxy,
                gh_proxy=(self.cfg.get("update_gh_proxy") or "").strip() or None,
                web_host=self.web_host, web_port=self.web_port,
            )
            # 脚本已 spawn，请求级锁到此为止；接下来靠脚本 pid 判存活
            pid = info.get("pid")
            if pid:
                self._update_pid = int(pid)
                self._update_until = time.monotonic() + self._UPDATE_TTL
            return web.json_response(info)
        except Exception as e:
            return web.json_response({"error": str(e)}, status=500)
        finally:
            # 无论成功失败都复位：脚本会接管真正的重启，标记不能留到进程结束
            self._updating = False

    async def api_update_status(self, req):
        upd = _updater()
        inst = upd.detect_install()
        root = Path(inst["root"]) if inst["root"] else Path.cwd()
        d = upd.read_status(root)
        d["updating"] = self._update_busy()
        d["current"] = upd.VERSION
        return web.json_response(d)

    def _account_rows(self):
        """Build per-account rows from cached quota + live cooldown state."""
        import time as _t
        if self.pool is None:
            return []
        snaps = self.pool.quota_snapshot()
        now = _t.monotonic()
        accts = self._traffic.get("accounts") or {}
        rows = []
        for i, (c, q) in enumerate(zip(self.pool.clients, snaps)):
            row = dict(q)
            row["cooling"] = self.pool._cool_until.get(i, 0) > now
            row["disabled"] = self.pool.is_disabled(i)
            # 邮箱和 uid 跟额度状态无关：451 拿不到 quota 时也要显示
            # 导入时从导出 JSON 带过来的值。缓存为空且额度正常才查 profile。
            row["email"] = (getattr(c, "_email", None)
                            or (c.email() if q.get("ok") else None))
            if not row.get("uid"):
                row["uid"] = getattr(c, "_uid", None)
            # 本地计量按账号归因：哪条连接用了哪个账号，就记到该账号头上
            slot = accts.get(self._acct_key(c), {})
            row["local_up_bytes"] = int(slot.get("up", 0))
            row["local_down_bytes"] = int(slot.get("down", 0))
            row["local_used_bytes"] = row["local_up_bytes"] + row["local_down_bytes"]
            rows.append(row)
        return rows

    async def api_accounts(self, req):
        if self.pool is None:
            return web.json_response({"accounts": [], "total_remaining_bytes": None,
                                      "unlimited": False,
                                      "local_used_bytes": self._local_used(),
                                      "local_up_bytes": int(self._traffic.get("up", 0)),
                                      "local_down_bytes": int(self._traffic.get("down", 0))})
        s = self.pool.summary()
        rows = self._account_rows()
        display_used = self._apply_usage_baseline(s.get("total_used_bytes"))
        return web.json_response({
            "accounts": rows,
            "total_remaining_bytes": s["total_remaining_bytes"],
            "total_used_bytes": s.get("total_used_bytes"),
            "total_max_bytes": s.get("total_max_bytes"),
            "unlimited": s["unlimited"],
            "strategy": s["strategy"],
            "local_used_bytes": self._local_used(),
            "local_up_bytes": int(self._traffic.get("up", 0)),
            "local_down_bytes": int(self._traffic.get("down", 0)),
            "display_used_bytes": display_used,
        })

    async def api_accounts_refresh(self, req):
        if self.pool is None:
            return web.json_response({"ok": False})
        await asyncio.to_thread(self.pool.refresh_quotas)
        return web.json_response({"ok": True})

    async def api_accounts_export(self, req):
        """Export selected accounts (by index) in one of the import formats.

        ``mode`` mirrors the 添加账号 dropdown:
          token    -> {"refresh_tokens": [...]}          (直接粘贴 refresh_token)
          cookie   -> {"accounts": [{uid,email,refresh_token}]}  (Cookie 导入可读回)
        password/session 登录后不保留原始密码/sessionToken，无法导出。"""
        if self.pool is None or not self.pool.clients:
            return web.json_response({"error": "无账号"}, status=400)
        try:
            body = await req.json()
        except Exception:
            body = {}
        mode = body.get("mode") or "cookie"
        if mode in ("password", "session"):
            return web.json_response({
                "error": "登录后仅保留 refresh_token，未保存密码/sessionToken，"
                         "请改用 refresh_token 或 Cookie 导出"}, status=400)
        n = len(self.pool.clients)
        raw = body.get("indices")
        if raw is None:
            sel = list(range(n))
        else:
            sel = []
            for x in raw:
                try:
                    i = int(x)
                except (TypeError, ValueError):
                    continue
                if 0 <= i < n and i not in sel:
                    sel.append(i)
            sel.sort()
        if not sel:
            return web.json_response({"error": "未选择账号"}, status=400)
        accounts = []
        for i in sel:
            c = self.pool.clients[i]
            email = getattr(c, "_email", None)
            if email is None:
                try:
                    email = await asyncio.to_thread(c.email)
                except Exception:
                    email = None
            accounts.append({
                "uid": getattr(c, "_uid", None),
                "email": email,
                "refresh_token": c.refresh_token,
            })
        if mode == "token":
            return web.json_response({
                "format": "fxproxy-refresh-tokens",
                "version": 1,
                "exported_at": int(time.time()),
                "refresh_tokens": [a["refresh_token"] for a in accounts],
            })
        return web.json_response({
            "format": "fxproxy-accounts",
            "version": 1,
            "exported_at": int(time.time()),
            "accounts": accounts,
        })

    async def api_account_remove(self, req):
        try:
            body = await req.json()
        except Exception:
            body = {}
        try:
            idx = int(body.get("index", -1))
        except (TypeError, ValueError):
            return web.json_response({"error": "index 无效"})
        if self.pool is None:
            return web.json_response({"error": "无账号"})
        try:
            await asyncio.to_thread(self.pool.remove, idx)
            await asyncio.to_thread(self._persist)
            return web.json_response({"ok": True, "account_count": len(self.pool.clients)})
        except Exception as e:
            return web.json_response({"error": str(e)})

    async def api_account_disable(self, req):
        """启用/禁用一个账号。禁用后不参与轮询与失败切换，但保留在池中。"""
        try:
            body = await req.json()
        except Exception:
            body = {}
        try:
            idx = int(body.get("index", -1))
        except (TypeError, ValueError):
            return web.json_response({"error": "index 无效"})
        if self.pool is None:
            return web.json_response({"error": "无账号"})
        if not 0 <= idx < len(self.pool.clients):
            return web.json_response({"error": "账号不存在"})
        disabled = bool(body.get("disabled"))
        key = TokenPool.acct_key(self.pool.clients[idx].refresh_token)
        cur = [str(k) for k in (self.cfg.get("disabled_accounts") or []) if k]
        if disabled:
            if key not in cur:
                cur.append(key)
        else:
            cur = [k for k in cur if k != key]
        self.cfg["disabled_accounts"] = cur
        self.pool.set_disabled(cur)
        await asyncio.to_thread(self._persist)
        return web.json_response({"ok": True, "disabled": disabled})

    async def api_strategy(self, req):
        try:
            body = await req.json()
        except Exception:
            body = {}
        strategy = body.get("strategy", "")
        if self.pool is None:
            return web.json_response({"error": "无账号"})
        try:
            self.pool.set_strategy(strategy)
            await asyncio.to_thread(self._persist)
            return web.json_response({"ok": True, "strategy": strategy})
        except Exception as e:
            return web.json_response({"error": str(e)})

    async def api_force_ipv4(self, req):
        """Toggle egress IPv4 forcing. Persists to config and hot-applies to
        any running ProxyServer instances (panel proxy, speedtest, vless bench)."""
        try:
            body = await req.json()
        except Exception:
            body = {}
        enabled = bool(body.get("enabled"))
        self.cfg["force_ipv4_egress"] = enabled
        try:
            cfgmod.save(self.cfg, self.config_path)
        except Exception as e:
            return web.json_response({"error": str(e)})
        for s in (self.srv, self._st_srv, self._bench):
            if s is not None:
                s.force_ipv4_egress = enabled
        return web.json_response({"ok": True, "force_ipv4_egress": enabled})

    async def api_runtime_ua(self, req):
        """Toggle Firefox UA spoofing for control-plane requests (token/status/
        pass/serverlist). Data-plane tunnels are unaffected."""
        try:
            body = await req.json()
        except Exception:
            body = {}
        enabled = bool(body.get("enabled"))
        value = "firefox" if enabled else ""
        self.cfg["runtime_user_agent"] = value
        try:
            cfgmod.save(self.cfg, self.config_path)
        except Exception as e:
            return web.json_response({"error": str(e)})
        set_default_user_agent(value)
        if self.pool is not None:
            sess = getattr(self.pool, "_session", None)
            if sess is not None:
                apply_user_agent(sess)
        return web.json_response({"ok": True, "runtime_user_agent": value})

    async def api_servers(self, req):
        # 服务器列表是 Mozilla 公开接口，不需要账号凭证；无账号时也要能列节点。
        # 用临时 client 拉取，避免依赖 self.pool 存在。
        from . import geo
        try:
            probe = GuardianClient("")
            picker = NodePicker(probe, None)
            await asyncio.to_thread(picker.refresh)
            merged: dict[str, dict] = {}
            for code, meta in picker._by_country.items():
                zh, continent = geo.label(code, meta.get("name"))
                if code not in merged:
                    merged[code] = {"code": code, "name": zh, "name_en": meta.get("name", code),
                                    "continent": continent, "nodes": 0}
                merged[code]["nodes"] += len(meta["nodes"])
            ordered = sorted(merged.items(), key=geo.sort_key)
            return web.json_response({
                "countries": [v for _, v in ordered],
                "error": None,
            })
        except Exception as e:
            return web.json_response({"countries": [], "error": str(e)})

    async def api_nodes(self, req):
        """Flatten the public server list into individual egress nodes.

        No credentials needed — the Mozilla serverlist is public. With
        ``?probe=1`` each node gets a TCP-connect latency measurement so the
        panel can show which endpoints are actually reachable from this host.
        """
        from . import geo
        want_probe = req.query.get("probe") in ("1", "true", "yes")

        def _collect():
            gc = GuardianClient("")
            by_country = gc.nodes_by_country()
            out = []
            for code, meta in by_country.items():
                zh, continent = geo.label(code, meta.get("name"))
                for host, port in meta["nodes"]:
                    out.append({
                        "code": code,
                        "name": zh,
                        "continent": continent,
                        "host": host,
                        "port": int(port),
                    })
            # 按洲域 → 国家 → 主机排序，前端无需再排
            order = {c: i for i, c in enumerate(geo.CONTINENT_ORDER)}
            out.sort(key=lambda n: (order.get(n["continent"], 99), n["name"], n["host"]))
            return out

        now = time.time()
        cache = _NODES_CACHE
        if not want_probe and cache["nodes"] is not None and now - cache["at"] < 60:
            # 60s 缓存：网关（3s 超时）与面板共用，避免每次重拉 serverlist
            nodes = [dict(n) for n in cache["nodes"]]
        else:
            try:
                nodes = await asyncio.to_thread(_collect)
            except Exception as e:
                return web.json_response({"nodes": [], "error": str(e)})
            cache.update(at=now, nodes=[dict(n) for n in nodes])

        if want_probe and nodes:
            def _probe(node):
                t0 = time.monotonic()
                try:
                    # TCP connect 探测：不发送任何协议数据，只看端口是否可达
                    with socket.create_connection((node["host"], node["port"]), timeout=4):
                        node["latency_ms"] = round((time.monotonic() - t0) * 1000)
                        node["ok"] = True
                except Exception:
                    node["latency_ms"] = None
                    node["ok"] = False
                return node

            # 16 并发：34 节点约 3 批，实测 ~5.7s 内完成
            with ThreadPoolExecutor(max_workers=16) as ex:
                nodes = list(ex.map(_probe, nodes))

        # 出口 IP：?egress=1 时实测探测（较慢，30-60s），否则读缓存
        if req.query.get("egress") in ("1", "true", "yes") and nodes:
            sem = asyncio.Semaphore(16)
            results = await asyncio.gather(
                *(self._probe_egress(n["host"], n["port"], sem) for n in nodes)
            )
            for host, ip in results:
                if ip:
                    Panel._egress_cache[host] = ip
        for n in nodes:
            n["egress_ip"] = Panel._egress_cache.get(n["host"])
            n["disabled"] = not self._node_enabled(n["host"])

        return web.json_response({"nodes": nodes})

    async def _start_proxy(self, country, node):
        """启动/切换代理，返回结果 dict。api_start 与开机自动恢复共用。"""
        if self.srv is not None:
            cur_node = getattr(self.srv.picker, "node", None)
            if node is None and cur_node is None and self.srv.picker.country == country:
                return {"ok": True, "already": True}
            if node is None:
                # country-level switch reuses the running server
                try:
                    self.srv.picker.node = None
                    await self.srv.switch_country(country)
                    return {"ok": True, "switched": True}
                except Exception as e:
                    return {"error": str(e)}
            # node-level selection needs a dedicated picker: restart
            try:
                await self.srv.stop()
            except Exception:
                pass
            self.srv = None
        if self.pool is None or not self.pool.tokens:
            # 空池非 None（历史配置 refresh_tokens=[] 或异常路径）时 clients[0]
            # 会裸抛 IndexError；这里一并挡掉。
            return {"error": "无账号，先添加"}
        try:
            picker = NodePicker(self.pool.clients[0], country, node,
                                  exclude=self._disabled_nodes())
            srv = ProxyServer(
                self.pool, picker,
                host=self.cfg.get("host", "127.0.0.1"),
                http_port=self.cfg.get("http_port", 8080),
                socks_port=self.cfg.get("socks_port", 1080),
                failover=self.cfg.get("failover", 3),
                force_ipv4_egress=self.cfg.get("force_ipv4_egress", False),
            )
            srv._on_traffic = self._add_traffic
            await srv.start()
            self.srv = srv
            return {"ok": True, "account_count": len(self.pool.clients),
                    "node": node or ""}
        except Exception as e:
            return {"error": str(e)}

    async def api_start(self, req):
        try:
            body = await req.json()
        except Exception:
            body = {}
        country = (body.get("country") or "").upper() or None
        node = (body.get("node") or "").strip() or None
        res = await self._start_proxy(country, node)
        if res.get("ok"):
            # 记住这次选择：更新/重启后据此自动恢复，不用再手动点一次。
            self.cfg["last_running"] = True
            self.cfg["last_country"] = country or ""
            self.cfg["last_node"] = node or ""
            self._panel_save()
        return web.json_response(res)

    async def restore_last(self):
        """面板/更新重启后恢复上次的代理运行状态。"""
        if not self.cfg.get("restore_on_start", True):
            return
        if not self.cfg.get("last_running"):
            return
        if self.pool is None or not self.pool.tokens:
            return
        country = (self.cfg.get("last_country") or "").upper() or None
        node = (self.cfg.get("last_node") or "").strip() or None
        res = await self._start_proxy(country, node)
        # 节点可能已下线/被禁用：逐级回退到国家、再到任意节点。
        if not res.get("ok") and node:
            res = await self._start_proxy(country, None)
        if not res.get("ok") and country:
            res = await self._start_proxy(None, None)
        if res.get("ok"):
            print(f"[fxproxy] 已恢复上次运行状态 country={country or '-'} "
                  f"node={node or '-'}")
        else:
            print(f"[fxproxy] 恢复运行状态失败：{res.get('error')}")

    async def api_speedtest(self, req):
        """Download benchmark pinned to one node via a temporary proxy
        instance on a free port pair; reports megabits per second."""
        try:
            body = await req.json()
        except Exception:
            body = {}
        node = (body.get("node") or "").strip() or None
        if self.pool is None or not self.pool.tokens:
            return web.json_response({"error": "无账号，先添加"})
        async with self._st_lock:
            if self._st_srv is not None:
                return web.json_response({"error": "已有测速在进行"})
            srv = None
            try:
                picker = NodePicker(self.pool.clients[0], None, node,
                                      exclude=self._disabled_nodes())
                st_port, _st_socks = _pick_free_ports()
                srv = ProxyServer(
                    self.pool, picker,
                    host="127.0.0.1", http_port=st_port, socks_port=_st_socks,
                    failover=1,
                    force_ipv4_egress=self.cfg.get("force_ipv4_egress", False),
                )
                # 测速实例也接流量回调：按实际转发字节统计（含 TLS/请求头，
                # 下载中途失败也照实计入），比只报 body 更准。
                srv._on_traffic = self._add_traffic
                await srv.start()
                self._st_srv = srv

                def _bench():
                    import requests as _rq
                    t0 = time.monotonic()
                    got = 0
                    proxy = f"http://127.0.0.1:{st_port}"
                    with _rq.get(
                        "https://speed.cloudflare.com/__down?bytes=8000000",
                        proxies={"http": proxy, "https": proxy},
                        stream=True, timeout=(5, 25),
                    ) as r:
                        r.raise_for_status()
                        for chunk in r.iter_content(65536):
                            got += len(chunk)
                    dt = time.monotonic() - t0
                    return {"bytes": got, "seconds": round(dt, 2),
                            "mbps": round(got * 8 / dt / 1e6, 1)}
                res = await asyncio.to_thread(_bench)
                return web.json_response({"ok": True, **res})
            except Exception as e:
                return web.json_response({"error": str(e)})
            finally:
                if srv is not None:
                    try:
                        await srv.stop()
                    except Exception:
                        pass
                self._st_srv = None

    async def api_stop(self, req):
        if self.srv is not None:
            await self.srv.stop()
            self.srv = None
        self.cfg["last_running"] = False
        self._panel_save()
        return web.json_response({"ok": True})

    async def api_ports(self, req):
        """改监听端口：落盘 config，运行中则原地重启。

        8080 在国内机器上基本是挤不进去的（Tomcat/Jenkins/一堆 dev server），
        让用户去改 config.json 再重启进程太重；这里一次请求搞定。
        """
        try:
            body = await req.json()
        except Exception:
            body = {}

        old_http = int(self.cfg.get("http_port", 8080) or 8080)
        old_socks = int(self.cfg.get("socks_port", 1080) or 1080)

        def _parse(field, default):
            raw = body.get(field)
            if raw in (None, ""):
                return default
            try:
                port = int(raw)
            except (TypeError, ValueError):
                raise ValueError(f"{field} 不是数字：{raw!r}")
            if not (1 <= port <= 65535):
                raise ValueError(f"{field} 超出范围 1-65535：{port}")
            return port

        try:
            http_port = _parse("http_port", old_http)
            socks_port = _parse("socks_port", old_socks)
        except ValueError as e:
            return web.json_response({"error": str(e)})

        if http_port == socks_port:
            return web.json_response({"error": "HTTP 与 SOCKS5 不能用同一个端口"})
        if self.web_port in (http_port, socks_port):
            return web.json_response(
                {"error": f"端口 {self.web_port} 是面板自己在用，换一个"}
            )

        if (http_port, socks_port) == (old_http, old_socks):
            return web.json_response({"ok": True, "unchanged": True,
                                      "http_port": http_port, "socks_port": socks_port})

        # 只检测真正变了的端口：没变的那个此刻可能正被自己监听。
        host = self.cfg.get("host", "127.0.0.1")
        probe_host = host if host not in ("0.0.0.0", "::", "*", "") else "127.0.0.1"
        for port, was in ((http_port, old_http), (socks_port, old_socks)):
            if port != was and not _port_free(probe_host, port):
                return web.json_response(
                    {"error": f"端口 {port} 已被其它程序占用，换一个"}
                )

        was_running = self.srv is not None
        country = self.srv.picker.country if was_running else (self.cfg.get("country") or None)
        node = (getattr(self.srv.picker, "node", None) or None) if was_running else None

        if was_running:
            try:
                await self.srv.stop()
            except Exception:
                pass
            self.srv = None

        self.cfg["http_port"] = http_port
        self.cfg["socks_port"] = socks_port
        self._persist()

        base = {"ok": True, "http_port": http_port, "socks_port": socks_port}
        if not was_running:
            return web.json_response(base)
        if self.pool is None or not self.pool.tokens:
            return web.json_response({**base, "stopped": True,
                                      "note": "端口已保存；没有账号，代理保持停止"})
        try:
            picker = NodePicker(self.pool.clients[0], country, node,
                                  exclude=self._disabled_nodes())
            srv = ProxyServer(
                self.pool, picker,
                host=host, http_port=http_port, socks_port=socks_port,
                failover=self.cfg.get("failover", 3),
                force_ipv4_egress=self.cfg.get("force_ipv4_egress", False),
            )
            srv._on_traffic = self._add_traffic
            await srv.start()
            self.srv = srv
        except Exception as e:
            # 已停的旧实例回不来，但端口值已经写盘，用户改完再点启动即可
            return web.json_response({**base, "restarted": False,
                                      "error": f"端口已保存，但按新端口重启失败：{e}"})
        return web.json_response({**base, "restarted": True})

    async def api_login(self, req):
        try:
            body = await req.json()
        except Exception:
            body = {}
        mode = body.get("mode") or "token"
        # 贴错框兜底：refresh_token 框里塞进整段插件 JSON / Cookie 头时，
        # 改道到批量解析。这里只纠正输入的分派，不改任何界面元素。
        if mode == "token":
            _rt = (body.get("refresh_token") or "").strip()
            if _rt and _looks_structured_credentials(_rt):
                mode = "cookie"
                body = {**body, "cookie": _rt}
        try:
            if mode == "token":
                rt = (body.get("refresh_token") or "").strip()
                if not rt:
                    return web.json_response({"error": "请粘贴 refresh_token"})
                def _verify_only(rt=rt):
                    # 裸 token 同理：OAuth 能换到 access_token 就算有效，
                    # 不拿 fpn/status 的 451 当凭证错误。
                    GuardianClient(rt).access_token
                await asyncio.to_thread(_verify_only)
                res = {"refresh_token": rt}
            elif mode in ("cookie", "session"):
                # 两种输入本质相同：一份文本里装着若干凭证。
                #   cookie  —— 插件 JSON / Cookie 头 / token 列表
                #   session —— 每行一个 sessionToken（插件「sessionToken」那一项）
                # 以前 session 分支把整段当一个 hex 解，插件导出 4 行拼起来
                # 260 字符，直接 binascii 报 Odd-length string，完全无法入池。
                # 现在两者共用解析 + 批量入池。
                from . import cookieutil
                raw = (body.get("cookie") if mode == "cookie"
                       else body.get("session_token")) or ""
                if not str(raw).strip():
                    return web.json_response(
                        {"error": "请粘贴凭证文本" if mode == "cookie" else "请粘贴 sessionToken"})
                try:
                    parsed = cookieutil.parse(raw)
                except Exception as e:
                    return web.json_response({"error": f"凭证格式无法识别：{e}"})

                existing = set(self.pool.tokens) if self.pool is not None else set()
                # 先刷新已有账号的 uid，才能判断“同账号新 cookie”该更新而非新增
                if self.pool is not None:
                    try:
                        await asyncio.to_thread(self.pool.quota_snapshot)
                    except Exception:
                        pass
                uid_map = self.pool.uid_index() if self.pool is not None else {}
                new_tokens: list[str] = []
                added, skipped, updated, errors = 0, 0, 0, []
                # 导出文件里带的邮箱：入池后直接贴到账号上，省一次 profile 请求，
                # 也让面板列表立刻显示邮箱而不是等第一次额度刷新。
                email_of: dict[str, str] = {}
                uid_of: dict[str, str] = {}
                for _a in parsed["accounts"]:
                    _tok = _a.get("session_token") or _a.get("refresh_token")
                    if _tok and _a.get("email"):
                        email_of[_tok] = _a["email"]
                    if _tok and _a.get("uid"):
                        uid_of[_tok] = str(_a["uid"])

                def _apply_meta(rt):
                    # 导出 JSON 里的邮箱/uid 直接贴到 client：区域受限时
                    # quota/profile 都拿不到，这两项不能跟着一起丢。
                    email = email_of.get(rt)
                    uid = uid_of.get(rt)
                    if self.pool is None or not (email or uid):
                        return
                    try:
                        idx = self.pool.tokens.index(rt)
                    except ValueError:
                        return
                    c = self.pool.clients[idx]
                    if email and not getattr(c, "_email", None):
                        c._email = email
                    if uid and not getattr(c, "_uid", None):
                        c._uid = uid

                def _verify(rt):
                    # 只验 refresh_token 本身：OAuth 端点没有区域限制。
                    # 旧版在这里调 quota()，会碰 vpn.mozilla.org/api/v1/fpn/status，
                    # 受限区域返回 451 unavailable_in_region，明明能换到
                    # access_token 的有效 token 全被判导入失败。
                    gc = GuardianClient(rt)
                    gc.access_token          # 触发 OAuth refresh，失败直接抛
                    try:
                        gc.quota()           # 能取到 uid/额度就取，取不到不影响入池
                    except Exception:
                        pass
                    return gc._uid

                async def _take(rt, label):
                    nonlocal added, skipped, updated
                    if rt in existing or rt in new_tokens:
                        skipped += 1
                        # 重复导入同一份 JSON 时也要补邮箱/uid：区域受限下
                        # 这些字段没法从 profile/status 重新拿回来。
                        _apply_meta(rt)
                        return
                    try:
                        uid = await asyncio.to_thread(_verify, rt) or uid_of.get(rt)
                    except Exception as e:
                        errors.append(f"{label} {str(rt)[:8]}…: {e}")
                        return
                    key = str(uid) if uid else None
                    if key and key in uid_map:
                        idx = uid_map[key]
                        if self.pool is not None and idx >= 0:
                            # 同账号（uid 相同）重新导入：原地换 token，不新增
                            self.pool.replace_token(idx, rt)
                            updated += 1
                        else:
                            skipped += 1  # 本批次内重复的 uid
                        return
                    if key:
                        uid_map[key] = -1  # 占位，后续同 uid 命中上面的分支
                    new_tokens.append(rt)
                    added += 1

                # 直接给的 refresh_token：验证后入池
                for rt in parsed["refresh_tokens"]:
                    await _take(rt, "refresh_token")

                # sessionToken → bootstrap → refresh_token → 入池
                if parsed["session_tokens"]:
                    try:
                        fxa = _fxa()
                    except Exception as e:
                        errors.append(f"登录依赖未安装（{e}）：{_login_dep_hint()}")
                    else:
                        for st in parsed["session_tokens"]:
                            try:
                                tok = await asyncio.to_thread(
                                    fxa.bootstrap, session_token=st)
                                await _take(tok["refresh_token"], "sessionToken")
                            except Exception as e:
                                errors.append(f"sessionToken {st[:8]}…: {e}")

                if not added and not skipped and not updated:
                    msg = "没有成功导入任何账号"
                    if errors:
                        msg += "：" + "; ".join(errors[:3])
                    return web.json_response({"error": msg})

                if self.pool is None:
                    # 全部验证通过后才建池，避免用空 token 列表触发 ValueError
                    self.pool = self._apply_pool_cfg(TokenPool(
                        new_tokens,
                        strategy=self.cfg.get("pool_strategy", "round-robin"),
                        cooldown=self.cfg.get("cooldown_seconds", 300),
                        quota_cache_ttl=self.cfg.get("quota_cache_ttl", 60),
                    ))
                else:
                    for rt in new_tokens:
                        try:
                            self.pool.add(rt)
                        except ValueError:
                            pass  # 并发下重复：幂等忽略
                for rt in new_tokens:
                    _apply_meta(rt)
                await asyncio.to_thread(self._persist)
                out = {"ok": True, "added": added, "skipped": skipped,
                       "updated": updated, "account_count": len(self.pool.clients)}
                if errors:
                    out["warnings"] = errors[:5]
                return web.json_response(out)
            elif mode in ("browser", "password"):
                try:
                    fxa = _fxa()  # 只在这两种登录模式才拉起重型依赖
                except Exception as e:
                    return web.json_response({
                        "error": f"登录依赖未安装（{e}）。执行这条命令后重启服务：\n"
                                 f"{_login_dep_hint()}"})
                if mode == "browser":
                    st = await asyncio.to_thread(fxa.browser_login)
                    res = await asyncio.to_thread(fxa.bootstrap, session_token=st)
                else:
                    email = (body.get("email") or "").strip()
                    password = body.get("password") or ""
                    if not (email and password):
                        return web.json_response({"error": "请填邮箱和密码"})
                    res = await asyncio.to_thread(
                        fxa.bootstrap, email=email, password=password)
            else:
                return web.json_response({"error": f"未知登录方式: {mode}"})

            rt = res["refresh_token"]

            def _probe_uid():
                gc = GuardianClient(rt)
                gc.quota()
                return gc._uid

            try:
                uid = await asyncio.to_thread(_probe_uid)
            except Exception:
                uid = None
            if self.pool is None:
                self.pool = self._make_pool()
            if self.pool is None:
                self.pool = self._apply_pool_cfg(TokenPool(
                    [rt],
                    cooldown=self.cfg.get("cooldown_seconds", 300),
                    quota_cache_ttl=self.cfg.get("quota_cache_ttl", 60),
                ))
                action = "added"
            else:
                # 让已有账号补全 uid，才能把“同账号新凭证”识别为更新
                try:
                    await asyncio.to_thread(self.pool.quota_snapshot)
                except Exception:
                    pass
                action = await asyncio.to_thread(self.pool.upsert, rt, uid)
            await asyncio.to_thread(self._persist)
            return web.json_response({"ok": True, "action": action,
                                      "account_count": len(self.pool.clients)})
        except Exception as e:
            return web.json_response({"error": str(e)})

    def _bridge_uuid(self) -> str:
        """VLESS uuid for the built-in /vless server.

        Prefer ``bridge/uuid.txt`` (shared with the optional external xray
        bridge). Git installs don't ship that file, so fall back to a value
        persisted in config, generating one on first use. This lets a fresh
        MonkeyCode/容器 deployment expose per-country nodes without a manual
        ``uuid.txt`` step.
        """
        try:
            p = Path(__file__).resolve().parent.parent / "bridge" / "uuid.txt"
            u = p.read_text().strip() if p.exists() else ""
            if u:
                return u
        except Exception:
            pass
        u = (self.cfg.get("vless_uuid") or "").strip()
        if u:
            return u
        import uuid as _uuid
        u = str(_uuid.uuid4())
        self.cfg["vless_uuid"] = u
        self._panel_save()
        return u

    def _bridge_host(self, req) -> str:
        host = req.host.split(":", 1)[0]
        if host in ("0.0.0.0", "::", "*"):
            host = "127.0.0.1"
        return self.cfg.get("sub_server") or host

    @staticmethod
    def _is_local_host(host: str) -> bool:
        return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::", "*")

    @staticmethod
    def _request_is_https(req) -> bool:
        # 反代五花八门：nginx 常用 X-Forwarded-Proto，Apache/Caddy 还可能用
        # Forwarded、X-Forwarded-Ssl、Front-End-Https。只认一个头会让「明明
        # 是 https 进来的」被判成 http，订阅就退化成三个本地入口。
        h = req.headers
        proto = (h.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
        if proto == "https":
            return True
        fwd = (h.get("Forwarded") or "").lower()
        if "proto=https" in fwd:
            return True
        if (h.get("X-Forwarded-Ssl") or "").strip().lower() == "on":
            return True
        if (h.get("Front-End-Https") or "").strip().lower() == "on":
            return True
        if (h.get("X-Url-Scheme") or "").strip().lower() == "https":
            return True
        return (req.scheme or "").lower() == "https"

    def _bridge_available(self, host: str, req=None) -> bool:
        """Whether to emit per-country vless nodes into the subscription.

        Those nodes hardcode port 443 + TLS, so they only work when the
        panel is reached over HTTPS (preview domain / TLS reverse proxy) or
        ``sub_server`` is explicitly set. On a bare HTTP deployment emitting
        them would replace the working http/socks entries with broken ones,
        so we keep the base subscription there.
        """
        if self._is_local_host(host):
            return False
        if not (self.cfg.get("sub_server") or "").strip():
            if req is None or not self._request_is_https(req):
                return False
        return bool(self._bridge_uuid())

    async def ws_echo(self, req):
        """Diagnostic: verifies WebSocket pass-through on this deployment."""
        ws = web.WebSocketResponse()
        await ws.prepare(req)
        async for msg in ws:
            if msg.type == web.WSMsgType.TEXT:
                await ws.send_str("echo:" + msg.data)
            elif msg.type == web.WSMsgType.ERROR:
                break
        return ws

    async def ws_bridge(self, req):
        """Reverse-proxy a WebSocket stream to the local xray bridge.

        Lets external clients reach the proxy through the panel's single
        exposed HTTP port: client --wss/gateway--> panel /vless --> xray
        (127.0.0.1:8081) --> fxproxy SOCKS5 --> Mozilla egress.
        """
        import aiohttp as _aio
        downstream = web.WebSocketResponse(autoping=True)
        await downstream.prepare(req)
        upstream_url = "ws://127.0.0.1:8081/vless"
        try:
            async with _aio.ClientSession() as session:
                async with session.ws_connect(
                    upstream_url, autoping=True, heartbeat=None
                ) as upstream:

                    async def _d2u():
                        async for msg in downstream:
                            if msg.type == web.WSMsgType.BINARY:
                                await upstream.send_bytes(msg.data)
                            elif msg.type == web.WSMsgType.TEXT:
                                await upstream.send_str(msg.data)
                            else:
                                break

                    async def _u2d():
                        async for msg in upstream:
                            if msg.type == _aio.WSMsgType.BINARY:
                                await downstream.send_bytes(msg.data)
                            elif msg.type == _aio.WSMsgType.TEXT:
                                await downstream.send_str(msg.data)
                            else:
                                break

                    await asyncio.gather(_d2u(), _u2d())
        except Exception:
            pass
        return downstream

    # ---- built-in vless server: one WS path per Fastly node -----------

    _nodes_cache: dict = {"data": None, "ts": 0.0}
    _egress_cache: dict = {}

    class _PreconnPool:
        """Idle TLS-ready connections to Fastly nodes.

        Each new client connection otherwise pays a full cross-region TLS
        handshake (~300ms) before CONNECT. Keeping a couple of pre-handshaked
        sockets per node turns that into a bare CONNECT round-trip. A tunnel
        can serve exactly one CONNECT, so entries are consumed, not reused;
        the pool is lazily replenished after each take.
        """

        def __init__(self, ssl_ctx, per_node=2, idle_ttl=40):
            self._ssl = ssl_ctx
            self._per = per_node
            self._ttl = idle_ttl
            self._idle: dict = {}
            self._locks: dict = {}

        def _lock(self, host):
            l = self._locks.get(host)
            if l is None:
                l = self._locks[host] = asyncio.Lock()
            return l

        async def _open(self, host, port):
            return await asyncio.wait_for(
                asyncio.open_connection(
                    host, port, ssl=self._ssl, server_hostname=host),
                timeout=6,
            )

        async def acquire(self, host, port):
            async with self._lock(host):
                lst = self._idle.get(host, [])
                now = time.monotonic()
                while lst:
                    r, w, ts = lst.pop()
                    if now - ts < self._ttl and not r.at_eof() and not w.is_closing():
                        asyncio.create_task(self._replenish(host, port))
                        return r, w
                    try:
                        w.close()
                    except Exception:
                        pass
            # 无空闲连接时现场握手。必须在锁外做：mux 会话下多条流会
            # 并发 acquire，锁内握手会把跨区 TLS 串行化（30 流 ≈ 9s+）。
            return await self._open(host, port)

        async def _replenish(self, host, port):
            async with self._lock(host):
                lst = self._idle.setdefault(host, [])
                if len(lst) >= self._per:
                    return
                try:
                    r, w = await self._open(host, port)
                    lst.append((r, w, time.monotonic()))
                except Exception:
                    pass

    async def _probe_egress(self, host, port, sem):
        """Tunnel through one node in plaintext HTTP to ipify; return its
        real egress IP (what target websites actually see)."""
        async with sem:
            try:
                reader, writer, _, gc = await asyncio.wait_for(
                    self._vless_open_tunnel(host, port, "api.ipify.org", 80),
                    timeout=30,
                )
                req = (b"GET / HTTP/1.1\r\nHost: api.ipify.org\r\n"
                       b"Connection: close\r\n\r\n")
                writer.write(req)
                await writer.drain()
                data = await asyncio.wait_for(reader.read(4096), timeout=10)
                # 出口探测也走隧道，收发字节计入本地统计（每节点约几十字节）
                self._add_traffic(len(req), len(data), gc)
                writer.close()
                body = (data.split(b"\r\n\r\n", 1)[1]
                        if b"\r\n\r\n" in data else b"").decode(errors="replace").strip()
                ip = body.splitlines()[-1].strip() if body else ""
                return host, (ip if ip.count(".") == 3 else None)
            except Exception:
                return host, None

    async def _public_nodes(self):
        """[(code, zh_name, host, port)] with a 300s cache; public list."""
        import time as _t
        c = Panel._nodes_cache
        if c["data"] is not None and _t.monotonic() - c["ts"] < 300:
            return c["data"]
        from . import geo

        def _fetch():
            gc = GuardianClient("")
            out = []
            for code, meta in gc.nodes_by_country().items():
                zh, _ = geo.label(code, meta.get("name"))
                for h, p in meta["nodes"]:
                    out.append((code, zh, h, int(p)))
            out.sort()
            return out
        try:
            c["data"] = await asyncio.to_thread(_fetch)
            c["ts"] = _t.monotonic()
        except Exception:
            c["data"] = c["data"] or []
        return c["data"]

    async def _vless_open_tunnel(self, node_host, node_port,
                                 target_host, target_port):
        """Open the Fastly tunnel pinned to one node, walking the account
        pool on auth failures (same policy as ProxyServer._open_tunnel).

        JWT is taken from the client cache on the hot path (no thread-pool
        hop); only an expired pass pays the to_thread round-trip. A single
        reused ProxyServer supplies the TLS context so bursts of Clash
        health checks don't churn SSLContexts.
        """
        if self.pool is None or not self.pool.tokens:
            raise web.HTTPServiceUnavailable(text="no account in pool")
        if self._bench is None:
            self._bench = ProxyServer(
                self.pool, NodePicker(self.pool.clients[0], None), failover=1,
                force_ipv4_egress=self.cfg.get("force_ipv4_egress", False))
            self._preconn = Panel._PreconnPool(self._bench._ssl)
        bench = self._bench
        accounts = self.pool.pick_many(len(self.pool.clients))
        last_err = None
        for _idx, gc in accounts:
            try:
                jwt = gc._pass
                if not jwt or time.time() >= gc._pass_exp - 60:
                    jwt = await asyncio.to_thread(gc.proxy_pass)
            except Exception as e:
                last_err = e
                self.pool.report_failure(gc)
                continue
            conn = None
            try:
                conn = await self._preconn.acquire(node_host, node_port)
            except Exception:
                conn = None
            try:
                reader, writer, leftover, _ = await bench._connect_one(
                    node_host, node_port, target_host, target_port, jwt, conn=conn
                )
                return reader, writer, leftover, gc
            except Exception as e:
                last_err = e
                if "401" in str(e) or "403" in str(e):
                    self.pool.report_failure(gc)
                # 预握手连接可能已被 Fastly 关闭：丢弃并现场重试一次
                if conn is not None:
                    try:
                        conn[1].close()
                    except Exception:
                        pass
                    try:
                        reader, writer, leftover, _ = await bench._connect_one(
                            node_host, node_port, target_host, target_port, jwt
                        )
                        return reader, writer, leftover, gc
                    except Exception as e2:
                        last_err = e2
        raise ConnectionError(f"tunnel via {node_host} failed: {last_err!r}")

    async def ws_vless(self, req):
        """Built-in minimal vless-over-ws server, one path per node.

        Path: /vless/<fastly-hostname> — the slug pins the egress node.
        Wire format (first frames, may be split): version(1) uuid(16)
        addonLen(1) addon command(1) port(2, BE) addrType(1) addr, then
        raw payload; everything after handshake is a plain bidirectional
        pipe between the WebSocket and the Fastly TLS tunnel.
        """
        uuid_hex = self._bridge_uuid()
        if not uuid_hex:
            raise web.HTTPNotFound()
        slug = req.match_info.get("slug", "").strip().lower()
        nodes = [n for n in await self._public_nodes() if self._node_enabled(n[2])]
        node = next((n for n in nodes if n[2] == slug), None)
        if node is None:
            # unknown or disabled slug: only enabled Fastly nodes are allowed
            raise web.HTTPNotFound()
        node_host, node_port = node[2], node[3]

        ws = web.WebSocketResponse(autoping=True, max_msg_size=4 * 1024 * 1024)
        await ws.prepare(req)

        buf = b""

        async def _need(n):
            nonlocal buf
            while len(buf) < n:
                msg = await ws.receive()
                if msg.type != web.WSMsgType.BINARY:
                    raise ConnectionError("client closed during handshake")
                buf += msg.data
            out, buf = buf[:n], buf[n:]
            return out

        try:
            expected = bytes.fromhex(uuid_hex.replace("-", ""))
            await _need(1)                                    # version
            got = await _need(16)                             # uuid
            if got != expected:
                await ws.close(code=web.WSCloseCode.VIOLATED_POLICY)
                return ws
            addon_len = (await _need(1))[0]
            if addon_len:
                await _need(addon_len)
            cmd = (await _need(1))[0]
            if cmd != 1:                                      # TCP only
                print(f"[vless] 拒绝 cmd={cmd}（非 TCP：多为 UDP/DNS）"
                      f" node={node_host}", flush=True)
                raise ConnectionError(f"unsupported vless command {cmd}")
            port = int.from_bytes(await _need(2), "big")
            atyp = (await _need(1))[0]
            if atyp == 1:
                import socket as _s
                target = _s.inet_ntoa(await _need(4))
            elif atyp == 2:
                ln = (await _need(1))[0]
                # 域名在 vless 线上是 ASCII（punycode 已由客户端转换）。
                # 不能用 decode("idna")：它对含下划线/非标准 label 的真实
                # 域名会抛 UnicodeError，导致大量正常请求被断连。
                target = (await _need(ln)).decode("ascii", "replace")
            elif atyp == 3:
                import socket as _s
                target = _s.inet_ntop(_s.AF_INET6, await _need(16))
            else:
                raise ConnectionError(f"bad addrType {atyp}")

            if "mux.sing-box.arpa" in target:
                # sing-mux 会话：把整条 wss 桥接到本地 Go mux 服务端，
                # 由它解复用；每个流再回到本面板按普通 vless 开 Fastly
                # 隧道。这样浏览器几十条连接只占一条到网关的 wss。
                await self._serve_mux_session(ws, buf, node_host, node_port)
                return ws

            reader, writer, leftover, gc = await self._vless_open_tunnel(
                node_host, node_port, target, port
            )
        except Exception as _e:
            print(f"[vless] 握手失败 target={locals().get('target','?')}:"
                  f"{locals().get('port','?')} {_e!r}", flush=True)
            try:
                await ws.close(code=web.WSCloseCode.ABNORMAL_CLOSURE)
            except Exception:
                pass
            return ws

        # vless response header: version 0, no addons
        try:
            await ws.send_bytes(b"\x00\x00")
        except Exception:
            try:
                writer.close()
            except Exception:
                pass
            return ws

        _stat = {"up": 0, "down": 0}

        async def _w2t():
            nonlocal buf
            if buf:
                writer.write(buf)
                await writer.drain()
                _stat["up"] += len(buf)
                buf = b""
            async for msg in ws:
                if msg.type == web.WSMsgType.BINARY:
                    writer.write(msg.data)
                    await writer.drain()
                    _stat["up"] += len(msg.data)
                else:
                    break

        async def _t2w():
            try:
                if leftover:
                    await ws.send_bytes(leftover)
                    _stat["down"] += len(leftover)
                while True:
                    data = await reader.read(65536)
                    if not data:
                        break
                    await ws.send_bytes(data)
                    _stat["down"] += len(data)
            except Exception:
                pass

        # 任一方向结束就收尾：目标站常用 Connection: close 主动断开，
        # 若此时仍等 _w2t 的 WS 消息会永久挂住，客户端拿不到关闭信号而
        # 卡死（测速短连接不暴露，真实浏览大量触发）。
        t_up = asyncio.create_task(_w2t())
        t_down = asyncio.create_task(_t2w())
        try:
            await asyncio.wait({t_up, t_down},
                               return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (t_up, t_down):
                if not t.done():
                    t.cancel()
            try:
                writer.close()
            except Exception:
                pass
            try:
                await ws.close()
            except Exception:
                pass
            self._add_traffic(_stat["up"], _stat["down"], gc)
        return ws

    async def _serve_mux_session(self, ws, buf, node_host, node_port):
        """Bridge a sing-mux wss session to the local Go mux server.

        The Go process demultiplexes the session and forwards each stream to
        a per-session ephemeral local port as ``socks5-addr + payload``. The
        per-stream handler below opens the pinned Fastly tunnel and pipes it.
        """
        mux_port = 19998
        session = {"w": None}

        async def on_stream(reader, writer):
            up_w = None
            gc = None
            meter = {"up": 0, "down": 0}
            try:
                atyp = (await reader.readexactly(1))[0]
                import socket as _s
                if atyp == 1:
                    th = _s.inet_ntoa(await reader.readexactly(4))
                elif atyp == 3:
                    ln = (await reader.readexactly(1))[0]
                    th = (await reader.readexactly(ln)).decode("ascii", "replace")
                elif atyp == 4:
                    th = _s.inet_ntop(_s.AF_INET6, await reader.readexactly(16))
                else:
                    return
                tp = int.from_bytes(await reader.readexactly(2), "big")
                r, up_w, leftover, gc = await self._vless_open_tunnel(
                    node_host, node_port, th, tp)
                if leftover:
                    writer.write(leftover)
                    await writer.drain()
                    meter["down"] += len(leftover)

                async def c2t():
                    try:
                        while True:
                            d = await reader.read(65536)
                            if not d:
                                break
                            up_w.write(d)
                            await up_w.drain()
                            meter["up"] += len(d)
                    except Exception:
                        pass

                async def t2c():
                    try:
                        while True:
                            d = await r.read(65536)
                            if not d:
                                break
                            writer.write(d)
                            await writer.drain()
                            meter["down"] += len(d)
                    except Exception:
                        pass

                t1 = asyncio.create_task(c2t())
                t2 = asyncio.create_task(t2c())
                try:
                    await asyncio.wait({t1, t2},
                                       return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for t in (t1, t2):
                        if not t.done():
                            t.cancel()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                except Exception:
                    pass
                if up_w is not None:
                    try:
                        up_w.close()
                    except Exception:
                        pass
                self._add_traffic(meter["up"], meter["down"], gc)

        try:
            server = await asyncio.start_server(on_stream, "127.0.0.1", 0)
        except Exception:
            await ws.close()
            return
        try:
            port = server.sockets[0].getsockname()[1]
            try:
                gr, gw = await asyncio.open_connection("127.0.0.1", mux_port)
            except Exception:
                print(f"[mux] 无法连接本地 mux 服务端 {mux_port}",
                      flush=True)
                await ws.close()
                return
            session["w"] = gw
            gw.write(port.to_bytes(2, "big"))
            await gw.drain()
            # vless 响应头，客户端跳过 2 字节后开始读 mux 帧
            try:
                await ws.send_bytes(b"\x00\x00")
            except Exception:
                return
            if buf:
                gw.write(buf)
                await gw.drain()

            async def ws2go():
                try:
                    async for msg in ws:
                        if msg.type == web.WSMsgType.BINARY:
                            gw.write(msg.data)
                            await gw.drain()
                        else:
                            break
                except Exception:
                    pass

            async def go2ws():
                try:
                    while True:
                        d = await gr.read(65536)
                        if not d:
                            break
                        await ws.send_bytes(d)
                except Exception:
                    pass

            t1 = asyncio.create_task(ws2go())
            t2 = asyncio.create_task(go2ws())
            try:
                await asyncio.wait({t1, t2},
                                   return_when=asyncio.FIRST_COMPLETED)
            finally:
                for t in (t1, t2):
                    if not t.done():
                        t.cancel()
        finally:
            try:
                server.close()
            except Exception:
                pass
            w = session.get("w")
            if w is not None:
                try:
                    w.close()
                except Exception:
                    pass
            try:
                await ws.close()
            except Exception:
                pass

    async def api_sub(self, req):
        """vless:// share links (base64 wrapped) for v2rayN / sing-box.

        When the bridge is deployed and reached via a public host, one
        entry per Fastly node is emitted so clients can hand-pick the
        egress; without bridge only the generic link is returned.
        """
        server = self._bridge_host(req)
        if not self._bridge_available(server, req):
            return web.json_response({"error": "vless bridge not deployed"})
        uuid = self._bridge_uuid()
        nodes = [n for n in await self._public_nodes() if self._node_enabled(n[2])]
        lines = []
        if nodes:
            for code, name, host, port in nodes:
                label = f"{code}-{name}"
                lines.append(
                    f"vless://{uuid}@{server}:443"
                    f"?encryption=none&security=tls&sni={server}"
                    f"&type=ws&host={server}"
                    f"&path=%2Fvless%2F{host}"
                    f"#{label}"
                )
        else:
            lines.append(
                f"vless://{uuid}@{server}:443"
                f"?encryption=none&security=tls&sni={server}"
                f"&type=ws&host={server}&path=%2Fvless#fxproxy-bridge")
        b64 = base64.b64encode(("\n".join(lines) + "\n").encode()).decode()
        return web.Response(
            text=b64,
            content_type="text/plain",
            headers={"Content-Disposition": 'attachment; filename="fxproxy-sub.txt"'},
        )

    async def api_clash(self, req):
        """Clash/Mihomo subscription served at /clash.yaml.

        The proxy host defaults to the Host header used to reach this panel
        (LAN IP / VPS domain), so importing from another device just works.
        A configured ``sub_server`` overrides it for split-horizon setups.
        When the vless bridge is deployed over a public host, one
        ``fxproxy-<code>`` node per Fastly location is appended so clients
        can hand-pick the egress node from the subscription itself.
        """
        from . import clashconf
        host = req.host.split(":", 1)[0]  # strip panel port
        # 0.0.0.0 is a bind address, not a reachable client address
        if host in ("0.0.0.0", "::", "*"):
            host = "127.0.0.1"
        server = self.cfg.get("sub_server") or host
        text = clashconf.build_clash_yaml(
            server=server,
            http_port=self.cfg.get("sub_http_port") or self.cfg.get("http_port", 8080),
            socks_port=self.cfg.get("sub_socks_port") or self.cfg.get("socks_port", 1080),
        )
        if self._bridge_available(server, req):
            nodes = [n for n in await self._public_nodes()
                     if self._node_enabled(n[2])]
            per_node = []
            if nodes:
                for code, name, nh, nport in nodes:
                    per_node.append(
                        f"  - name: \"fxproxy-{code}-{name}\"\n"
                        "    type: vless\n"
                        f"    server: \"{server}\"\n"
                        "    port: 443\n"
                        f"    uuid: {self._bridge_uuid()}\n"
                        "    tls: true\n"
                        f"    servername: \"{server}\"\n"
                        "    network: ws\n"
                        "    ws-opts:\n"
                        f"      path: /vless/{nh}\n"
                        "    udp: false\n"
                        "    ip-version: ipv4\n"
                    )
            else:
                per_node.append(
                    "  - name: \"fxproxy-vless-ws\"\n"
                    "    type: vless\n"
                    f"    server: \"{server}\"\n"
                    "    port: 443\n"
                    f"    uuid: {self._bridge_uuid()}\n"
                    "    tls: true\n"
                    f"    servername: \"{server}\"\n"
                    "    network: ws\n"
                    "    ws-opts:\n"
                    "      path: /vless\n"
                    "    udp: false\n"
                    "    ip-version: ipv4\n"
                )
            block = "".join(per_node) + "\n"
            marker = "proxy-groups:"
            if marker in text:
                head, tail = text.split(marker, 1)
                if nodes:
                    names = "".join(f"      - fxproxy-{c}-{n}\n"
                                    for c, n, _, _ in nodes)
                    # 提供两个聚合组：
                    #  - fxproxy-auto：load-balance 轮询全部节点（多节点/多连接
                    #    叠加带宽），但每条新连接会换节点、重建 wss，链路差时
                    #    开销大，故不设为默认。
                    #  - fxproxy-fast：url-test 自动选最快节点并固定使用，只在
                    #    失效时切换，最稳，作为 PROXY 默认。
                    lb_group = (
                        "\n  - name: \"fxproxy-auto\"\n"
                        "    type: load-balance\n"
                        "    url: https://www.gstatic.com/generate_204\n"
                        "    interval: 600\n"
                        "    lazy: true\n"
                        "    strategy: round-robin\n"
                        "    proxies:\n"
                        + names
                        + "\n  - name: \"fxproxy-fast\"\n"
                        "    type: url-test\n"
                        "    url: https://www.gstatic.com/generate_204\n"
                        "    interval: 600\n"
                        "    tolerance: 80\n"
                        "    lazy: true\n"
                        "    proxies:\n"
                        + names
                    )
                    new_group = ("      - fxproxy-fast\n"
                                 "      - fxproxy-auto\n"
                                 + names)
                else:
                    lb_group = ""
                    new_group = ('      - fxproxy-vless-ws\n'
                                 '      - "fxproxy-http"\n')
                # per-node 节点进 proxies 列表；负载均衡组进 proxy-groups
                text = (head.rstrip("\n") + "\n" + block
                        + marker + lb_group
                        + tail.replace('      - "fxproxy-http"\n',
                                       new_group, 1))
                # 有内置 vless 节点时，彻底移除指向网关裸端口的
                # http/socks5 代理。它们只在本地直连场景可用，走公网
                # 网关时 TCP 能握手但代理语义无响应，客户端选中就是
                # ERR_EMPTY_RESPONSE。provider 模式也会导出它们，属陷阱。
                import re as _re
                for _dead in ("fxproxy-http", "fxproxy-socks5"):
                    text = _re.sub(
                        r'  - name: "' + _re.escape(_dead) + r'"\n(?:    .*\n)*',
                        "", text)
                    # 同时清掉组内对这些已删除代理的引用，避免悬空引用
                    text = text.replace(f'      - "{_dead}"\n', "")

        else:
            text = ("# 未生成国家节点：当前订阅通过明文 HTTP 或本机地址访问。\n"
                    "# 国家节点固定使用 443/TLS，需改用 HTTPS 域名访问，或在\n"
                    "# config.json 设置 sub_server 为公网域名后重启面板。\n") + text

        # ?provider=1：只留 proxies 段，给 mihomo 当 proxy-provider 用。
        # 完整配置（含 port/mode/rules）塞进 provider 会把客户端的端口和规则顶掉，
        # 所以这里切出 proxies 块，其它字段一律不带。
        if req.query.get("provider") in ("1", "true", "yes"):
            lines = text.splitlines()
            out, keep = [], False
            for line in lines:
                if line.rstrip() == "proxies:":
                    keep = True
                elif keep and line and not line[0].isspace():
                    break          # 到了 proxy-groups: 之类的顶层键，停
                if keep:
                    out.append(line)
            text = "\n".join(out) + "\n"
            fname = "fxproxy-provider.yaml"
        else:
            fname = "fxproxy.yaml"

        headers = {"Content-Disposition": f'attachment; filename="{fname}"'}
        userinfo = await self._subscription_userinfo()
        if userinfo:
            headers["subscription-userinfo"] = userinfo
        return web.Response(
            text=text,
            content_type="text/yaml",
            charset="utf-8",
            headers=headers,
        )

    async def _subscription_userinfo(self):
        """Build the ``subscription-userinfo`` header Clash/FlClash reads to
        show traffic quota. Format: upload/download/total in bytes, expire as a
        unix timestamp (0 = no expiry). ``total=0`` is rendered as unlimited by
        the clients, which matches accounts with no cap.

        Firefox 免费账号的 x-quota 头始终返回满额（不会扣减）。逻辑见
        ``_apply_usage_baseline``：Firefox 一旦报告真实用量就以它为基线，
        之后在它的基础上继续叠加本地新增；Firefox 不计量（恒为 0）时才
        纯用本地观测兜底。
        """
        if self.pool is None:
            return None
        try:
            s = await asyncio.to_thread(self.pool.summary)
        except Exception:
            s = {}
        total = s.get("total_max_bytes") or 0
        if s.get("unlimited"):
            total = 0
        ff_used = s.get("total_used_bytes")
        if ff_used is None:
            rem = s.get("total_remaining_bytes")
            if rem is not None and total:
                ff_used = max(0, total - rem)
        used = self._apply_usage_baseline(ff_used)
        if int(self._traffic.get("ff_seen", 0)) > 0:
            # 有 Firefox 基线：总量已含基线，无法拆分上下行，全部计入 download
            upload, download = 0, used
        else:
            upload = int(self._traffic.get("up", 0))
            download = int(self._traffic.get("down", 0))
        return (f"upload={upload}; download={download}; "
                f"total={int(total)}; expire=0")

    async def api_config(self, req):
        if self.pool is None or not self.pool.tokens:
            return web.json_response({"error": "尚未登录/无凭证"})
        cfg = {
            "refresh_tokens": self.pool.tokens,
            "refresh_token": self.pool.tokens[0],   # 兼容老客户端
            "pool_strategy": self.pool.strategy,
            "cooldown_seconds": self.pool.cooldown,
            "quota_cache_ttl": self.pool.quota_cache_ttl,
            "country": (self.srv.picker.country if self.srv is not None
                        else self.cfg.get("country") or "US"),
            "host": self.cfg.get("host", "127.0.0.1"),
            "http_port": self.cfg.get("http_port", 8080),
            "socks_port": self.cfg.get("socks_port", 1080),
            "failover": self.cfg.get("failover", 3),
        }
        return web.json_response({"config": json.dumps(cfg, indent=2, ensure_ascii=False)})

    async def api_egress(self, req):
        if self.srv is None:
            return web.json_response({"error": "代理未运行"})
        host = self.cfg.get("host", "127.0.0.1")
        port = self.cfg.get("http_port", 8080)

        def _probe():
            proxy = f"http://{host}:{port}"
            op = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": proxy, "https": proxy})
            )
            return op.open("https://api.ipify.org", timeout=20).read().decode()

        try:
            ip = await asyncio.to_thread(_probe)
            return web.json_response({"ip": ip.strip()})
        except Exception as e:
            return web.json_response({"error": str(e)})


def run_web(config_path=None, web_host="127.0.0.1", web_port=8765, open_browser=True):
    panel = Panel(config_path, web_host=web_host, web_port=web_port)
    app = web.Application(middlewares=[panel_auth_middleware(panel)])

    async def _enlarge_executor(_app):
        # Default asyncio pool is min(32, cpu+4) = 6 on 2-core hosts, which
        # serialises Clash health checks across 34 nodes. Widen it.
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=64))

    app.on_startup.append(_enlarge_executor)

    async def _start_muxserver(_app):
        # 若外部已在 19998 上跑着 muxserver，直接复用。
        try:
            _r, _w = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", 19998), timeout=0.5)
            _w.close()
            print("[mux] 复用已在运行的 muxserver :19998")
            return
        except Exception:
            pass
        import os as _os
        import subprocess as _sp
        base = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
        exe = _os.environ.get("FXPROXY_MUXSERVER") or _os.path.join(
            base, "muxserver", "muxserver")
        if not _os.path.exists(exe):
            print("[mux] 未找到 muxserver，多路复用不可用（普通 vless 仍工作）")
            return
        try:
            proc = _sp.Popen([exe, "127.0.0.1:19998"],
                             stdout=_sp.DEVNULL, stderr=_sp.DEVNULL)
            panel._mux_proc = proc
            print(f"[mux] muxserver 已启动 pid={proc.pid}")
        except Exception as e:
            print(f"[mux] muxserver 启动失败: {e!r}")

    async def _stop_muxserver(_app):
        proc = getattr(panel, "_mux_proc", None)
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    app.on_startup.append(_start_muxserver)

    async def _restore_last(_app):
        # 更新/重启后按上次的 country/node 自动重开代理。放后台任务，
        # 不阻塞面板端口就绪；失败只打日志，不影响面板本身。
        panel._restore_task = asyncio.create_task(panel.restore_last())

    app.on_startup.append(_restore_last)
    app.on_cleanup.append(_stop_muxserver)
    app.add_routes([
        web.get("/", panel.index),
        web.get("/api/panel/auth", panel.api_panel_auth),
        web.post("/api/panel/login", panel.api_panel_login),
        web.post("/api/panel/logout", panel.api_panel_logout),
        web.post("/api/panel/password", panel.api_panel_password),
        web.get("/api/state", panel.api_state),
        web.get("/api/accounts", panel.api_accounts),
        web.post("/api/accounts/refresh", panel.api_accounts_refresh),
        web.post("/api/accounts/export", panel.api_accounts_export),
        web.post("/api/account/remove", panel.api_account_remove),
        web.post("/api/account/disable", panel.api_account_disable),
        web.post("/api/strategy", panel.api_strategy),
        web.post("/api/force-ipv4", panel.api_force_ipv4),
        web.post("/api/runtime-ua", panel.api_runtime_ua),
        web.get("/api/servers", panel.api_servers),
        web.get("/api/nodes", panel.api_nodes),
        web.post("/api/nodes/disable", panel.api_node_disable),
        web.post("/api/speedtest", panel.api_speedtest),
        web.get("/ws-echo", panel.ws_echo),
        web.get("/vless", panel.ws_bridge),
        web.get(r"/vless/{slug:.+}", panel.ws_vless),
        web.get("/sub", panel.api_sub),
        web.post("/api/start", panel.api_start),
        web.post("/api/stop", panel.api_stop),
        web.post("/api/ports", panel.api_ports),
        web.get("/api/version", panel.api_version),
        web.post("/api/update", panel.api_update),
        web.get("/api/update/status", panel.api_update_status),
        web.post("/api/login", panel.api_login),
        web.get("/api/egress", panel.api_egress),
        web.get("/api/config", panel.api_config),
        web.get("/clash.yaml", panel.api_clash),
    ])
    url = f"http://{web_host}:{web_port}"
    print(f"[fxproxy] 控制面板: {url}  (Ctrl+C 退出)")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    web.run_app(app, host=web_host, port=web_port, print=None)
