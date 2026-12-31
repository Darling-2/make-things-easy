// transcript.js — 会话转录渲染（安全 Markdown-lite 气泡，任务详情与项目抽屉共用）
import { h, pill, md, fmtInt, humanRole } from '../dom.js';
import { digestBanner } from './visual-blocks.js';

const ROLE_TEXT = { user: '任务指令', assistant: '输出', tool: '工具', system: '系统' };
const TOOL_TEXT = { cli: '命令行', human: '人工', api: '接口' };

/** 拆开「角色说明 + 任务简报」：转录里 user 消息可能是 `[role] 角色提示词\n\n---\n\n任务提示词`。 */
export function splitUserContent(content) {
  let text = String(content || '');
  let role = '';
  const m = /^\[([a-z_]+)\]\s+/.exec(text);
  if (m) { role = m[1]; text = text.slice(m[0].length); }
  const sep = '\n\n---\n\n';
  const i = text.indexOf(sep);
  if (i > 0) {
    return { role, rolePrompt: text.slice(0, i), taskPrompt: text.slice(i + sep.length) };
  }
  return { role, rolePrompt: '', taskPrompt: text };
}

export function messageBlock(m) {
  const role = String(m.role || 'assistant');
  const known = ['user', 'assistant', 'tool', 'system'].includes(role) ? role : 'system';
  const content = String(m.content || '');
  const split = known === 'user'
    ? splitUserContent(content)
    : { role: '', rolePrompt: '', taskPrompt: content };
  const main = split.taskPrompt;
  const chars = main.replace(/\s+/g, '').length;
  const block = h('div', { class: `msg ${known}` });
  block.appendChild(h('div', { class: 'msg-head' },
    h('span', { class: 'msg-role', text: ROLE_TEXT[known] || role, title: role }),
    split.role ? pill(humanRole(split.role), 'muted') : null,
    m.tool ? pill(TOOL_TEXT[m.tool] || m.tool, 'muted') : null,
    known === 'user' && main.length > 360
      ? h('span', { class: 'msg-len', text: `${fmtInt(chars)} 字` }) : null,
    m.content_truncated ? pill('已截断', 'warn') : null,
    m.ts ? h('span', { style: { marginLeft: 'auto' }, text: m.ts }) : null,
  ));
  // 角色说明（系统提示词）默认折成一行的 details；任务简报单独显示。
  if (split.rolePrompt) {
    const rpChars = split.rolePrompt.replace(/\s+/g, '').length;
    const rpBody = h('div', { class: 'msg-body' });
    rpBody.appendChild(md(split.rolePrompt));
    block.appendChild(h('details', { class: 'msg-brief' },
      h('summary', { text: `角色说明 · ${fmtInt(rpChars)} 字` }),
      rpBody,
    ));
  }
  const body = h('div', { class: 'msg-body' });
  const digest = known === 'assistant' ? digestBanner(main, { label: '输出摘要', renderFull: (txt) => md(txt) }) : null;
  body.appendChild(digest || md(main));

  // 任务指令（派给 agent 的长 prompt）默认折叠成几行；助手长输出同样可展开。
  const promptLong = known === 'user' && main.length > 360;
  const replyLong = known !== 'user' && main.length > 2600;
  if (promptLong || replyLong) {
    body.classList.add('collapsed');
    if (promptLong) body.classList.add('prompt');
    const expand = h('button', {
      class: 'btn sm ghost msg-toggle',
      text: promptLong ? `展开全文 · ${fmtInt(chars)} 字` : '展开全部',
    });
    expand.addEventListener('click', () => {
      const collapsed = body.classList.toggle('collapsed');
      expand.textContent = collapsed
        ? (promptLong ? `展开全文 · ${fmtInt(chars)} 字` : '展开全部')
        : '收起';
    });
    block.appendChild(h('div', { class: 'msg-expand' }, expand));
  }
  return block;
}

export function chatList(messages) {
  const host = h('div', { class: 'chat' });
  for (const m of messages || []) host.appendChild(messageBlock(m));
  return host;
}

export function parseSessionKey(key) {
  const parts = String(key || '').split(':');
  if (parts.length >= 3) {
    let idx = 2;
    if (/^e\d+$/.test(parts[idx] || '')) idx += 1;
    const role = parts[idx] || '会话';
    const rest = parts.slice(idx + 1);
    const task = rest[0] === 'task' ? rest.slice(1).join(':') : '';
    return { unit: parts[1] || '', role, task };
  }
  const role = parts[0] || '会话';
  const rest = parts.slice(1);
  const task = rest[0] === 'task' ? rest.slice(1).join(':') : '';
  return { unit: '', role, task };
}