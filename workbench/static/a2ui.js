(() => {
  'use strict';

  const ALLOWED_TYPES = Object.freeze([
    'Card', 'Table', 'Metric', 'Diff', 'Alert', 'Badge', 'Form', 'ActionBar',
  ]);
  const tones = ['neutral', 'brand', 'info', 'success', 'warning', 'destructive'];
  const variants = ['default', 'primary', 'outline', 'secondary', 'ghost', 'destructive'];
  const receiptRoutes = Object.freeze({
    PROJECT_DECISION: ['api/receipts/project-decision', '项目决策', 'project_id', 'action'],
    IDEA_DECISION: ['api/receipts/idea-decision', '点子决策', 'idea_id', 'action'],
    SYNERGY_PROMOTE: ['api/receipts/synergy-promote', '组合立项', 'group_id', 'mode'],
    DISPATCH_RESEARCH: ['api/canvas/dispatch-research', '派发云端调研', 'title',
      'recommended_form', 'target_person', 'problem_desc', 'idea_id'],
  });
  const safeText = (value) => ['string', 'number', 'boolean'].includes(typeof value) ? String(value) : '';
  const list = (value, limit) => Array.isArray(value) ? value.slice(0, limit) : [];

  function element(tag, className, value) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = safeText(value);
    return node;
  }

  function toneClass(tone) {
    return ' a2ui-tone-' + (tones.includes(tone) ? tone : 'neutral');
  }

  function button(label, variant) {
    const node = element('button', 'a2ui-btn whitespace-nowrap a2ui-btn-' +
      (variants.includes(variant) ? variant : 'outline'), label);
    node.type = 'button';
    return node;
  }

  function changedLines(before, after) {
    const a = before ? before.split(/\r?\n/) : [];
    const b = after ? after.split(/\r?\n/) : [];
    let prefix = 0;
    let tail = 0;
    while (prefix < Math.min(a.length, b.length) && a[prefix] === b[prefix]) prefix++;
    while (tail < Math.min(a.length, b.length) - prefix &&
           a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
    const endA = a.length - tail;
    const endB = b.length - tail;
    const n = endA - prefix;
    const m = endB - prefix;
    const rows = a.slice(0, prefix).map((line) => ['same', line]);
    // Bound the longest-common-subsequence matrix for model-supplied text.
    if (n * m > 65536 || !n || !m) {
      a.slice(prefix, endA).forEach((line) => rows.push(['del', line]));
      b.slice(prefix, endB).forEach((line) => rows.push(['add', line]));
    } else {
      const scores = Array.from({length: n + 1}, () => new Uint16Array(m + 1));
      for (let i = n - 1; i >= 0; i--) {
        for (let j = m - 1; j >= 0; j--) {
          scores[i][j] = a[prefix + i] === b[prefix + j] ? 1 + scores[i + 1][j + 1] :
            Math.max(scores[i + 1][j], scores[i][j + 1]);
        }
      }
      let i = 0;
      let j = 0;
      while (i < n || j < m) {
        if (i < n && j < m && a[prefix + i] === b[prefix + j]) {
          rows.push(['same', a[prefix + i]]);
          i++;
          j++;
        } else if (i < n && (j === m || scores[i + 1][j] >= scores[i][j + 1])) {
          rows.push(['del', a[prefix + i++]]);
        } else {
          rows.push(['add', b[prefix + j++]]);
        }
      }
    }
    a.slice(endA).forEach((line) => rows.push(['same', line]));
    return rows;
  }

  function renderDiff(data) {
    const root = element('section', 'a2ui-diff');
    const header = element('div', 'a2ui-diff-head');
    header.append(element('strong', 'a2ui-title', data.filename));
    const changes = changedLines(safeText(data.before).slice(0, 12000), safeText(data.after).slice(0, 12000));
    const lines = element('div', 'a2ui-diff-lines');
    let additions = 0;
    let deletions = 0;
    let before = 0;
    let after = 0;
    for (const [kind, line] of changes) {
      if (kind === 'add') additions++;
      if (kind === 'del') deletions++;
      const row = element('div', 'a2ui-diff-row a2ui-diff-' + kind);
      const oldNumber = kind === 'add' ? '' : ++before;
      const newNumber = kind === 'del' ? '' : ++after;
      const prefix = kind === 'add' ? '+' : (kind === 'del' ? '-' : ' ');
      row.append(element('span', 'a2ui-gutter', oldNumber), element('span', 'a2ui-gutter', newNumber),
        element('code', 'a2ui-diff-code', prefix + ' ' + line));
      lines.append(row);
    }
    header.append(element('span', 'a2ui-badge a2ui-diff-add', '+' + additions),
      element('span', 'a2ui-badge a2ui-diff-del', '-' + deletions));
    root.append(header, lines);
    return root;
  }

  function renderTable(data) {
    const wrap = element('div', 'a2ui-table-wrap');
    const table = element('table', 'a2ui-table');
    const thead = element('thead', '');
    const head = element('tr', '');
    const columns = list(data.columns, 12);
    for (const column of columns) {
      const th = element('th', 'whitespace-nowrap', column);
      th.scope = 'col';
      head.append(th);
    }
    thead.append(head);
    const tbody = element('tbody', '');
    list(data.rows, 40).forEach((row, i) => {
      if (!Array.isArray(row)) return;
      const tr = element('tr', i === data.highlightRow ? 'a2ui-highlight' : '');
      columns.forEach((_, j) => tr.append(element('td', '', row[j])));
      tbody.append(tr);
    });
    table.append(thead, tbody);
    wrap.append(table);
    return wrap;
  }

  function renderForm(data, onSubmit) {
    const form = element('form', 'a2ui-form');
    const controls = new Map();
    for (const field of list(data.fields, 16)) {
      if (!field || !['text', 'number', 'select', 'checkbox'].includes(field.type)) continue;
      const name = safeText(field.name || field.id);
      if (!name || controls.has(name)) continue;
      const label = element('label', 'a2ui-field', field.label || name);
      const control = element(field.type === 'select' ? 'select' : 'input', 'a2ui-input');
      if (field.type === 'select') {
        for (const option of list(field.options, 24)) {
          const item = option && typeof option === 'object' ? option : {value: option, label: option};
          const opt = element('option', '', item.label || item.value);
          opt.value = safeText(item.value);
          control.append(opt);
        }
      } else {
        control.type = field.type;
        if (field.type === 'number') control.step = 'any';
        if (field.type === 'text') control.maxLength = 400;
      }
      const value = field.value ?? field.default;
      if (field.type === 'checkbox') control.checked = value === true;
      else if (field.type !== 'select' || safeText(value)) control.value = safeText(value);
      control.required = field.required === true;
      controls.set(name, control);
      label.append(control);
      form.append(label);
    }
    const submit = button(data.submit_label || '提交', 'primary');
    submit.type = 'submit';
    submit.disabled = typeof onSubmit !== 'function';
    form.append(submit);
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (submit.disabled) return;
      const values = Object.create(null);
      for (const [name, control] of controls) {
        if (control.type === 'checkbox') values[name] = control.checked;
        else if (control.type === 'number') values[name] = control.value === '' ? null : control.valueAsNumber;
        else values[name] = control.value;
      }
      submit.disabled = true;
      try {
        await onSubmit(safeText(data.form_id), values);
      } finally {
        submit.disabled = false;
      }
    });
    return form;
  }

  function renderSurface(surface, handlers = {}) {
    const root = element('section', 'a2ui-surface');
    let budget = 64;

    function render(parent, items, depth) {
      if (depth > 4) return;
      for (const item of list(items, 24)) {
        if (budget-- <= 0) break;
        const data = item && ALLOWED_TYPES.includes(item.type) ? item :
          {type: 'Alert', tone: 'info', title: '已拦截非白名单组件', body: '组件类型未识别'};
        if (data.type === 'Card') {
          const card = element('section', 'a2ui-card');
          const head = element('header', 'a2ui-card-head');
          head.append(element('h3', 'a2ui-title', data.title));
          if (data.badge) {
            const badge = typeof data.badge === 'object' ? data.badge : {text: data.badge};
            head.append(element('span', 'a2ui-badge' + toneClass(badge.tone), badge.text));
          }
          card.append(head);
          if (data.subtitle) card.append(element('div', 'a2ui-subtitle', data.subtitle));
          const children = element('div', 'a2ui-card-children');
          render(children, data.children, depth + 1);
          card.append(children);
          parent.append(card);
        } else if (data.type === 'Metric') {
          const metric = element('section', 'a2ui-metric' + toneClass(data.tone));
          metric.append(element('div', 'a2ui-label', data.label), element('strong', 'a2ui-value', data.value));
          if (data.delta !== undefined) metric.append(element('div', 'a2ui-label', data.delta));
          parent.append(metric);
        } else if (data.type === 'Table') {
          parent.append(renderTable(data));
        } else if (data.type === 'Diff') {
          parent.append(renderDiff(data));
        } else if (data.type === 'Badge') {
          parent.append(element('span', 'a2ui-badge' + toneClass(data.tone), data.text));
        } else if (data.type === 'Alert') {
          const alert = element('aside', 'a2ui-alert' + toneClass(data.tone));
          alert.append(element('strong', 'a2ui-title', data.title), element('p', '', data.body));
          parent.append(alert);
        } else if (data.type === 'Form') {
          parent.append(renderForm(data, handlers.onFormSubmit));
        } else if (data.type === 'ActionBar') {
          const bar = element('div', 'a2ui-actions');
          for (const action of list(data.actions, 8)) {
            if (!action || !(['OPEN_CANVAS', 'DISMISS_SURFACE'].includes(action.receiptType) ||
                Object.hasOwn(receiptRoutes, action.receiptType))) continue;
            const control = button(action.label || action.receiptType, action.variant);
            control.disabled = action.receiptType !== 'DISMISS_SURFACE' && !handlers.onAction;
            control.addEventListener('click', async () => {
              if (control.disabled) return;
              control.disabled = true;
              if (action.receiptType === 'DISMISS_SURFACE') root.remove();
              try {
                await handlers.onAction?.(action, root);
              } finally {
                control.disabled = false;
              }
            });
            bar.append(control);
          }
          parent.append(bar);
        }
      }
    }

    if (surface?.title) root.append(element('h3', 'a2ui-title', surface.title));
    if (surface?.subtitle) root.append(element('div', 'a2ui-subtitle', surface.subtitle));
    render(root, surface?.components, 1);
    return root;
  }

  function mountSurface(slot, surface, handlers, dismissed, key) {
    function draw() {
      if (dismissed.has(key)) {
        const restore = button('展开结构化卡片', 'outline');
        restore.addEventListener('click', () => {
          dismissed.delete(key);
          draw();
        });
        slot.replaceChildren(restore);
      } else {
        slot.replaceChildren(renderSurface(surface, {
          ...handlers,
          onAction(action, root) {
            if (action.receiptType === 'DISMISS_SURFACE') {
              dismissed.add(key);
              draw();
              slot.firstElementChild.focus();
              return;
            }
            return handlers.onAction?.(action, root);
          },
        }));
      }
    }
    draw();
  }

  function mountMessageSurfaces(box, messages, handlers, dismissed) {
    for (const slot of box.querySelectorAll('[data-a2ui-message]')) {
      const index = Number(slot.dataset.a2uiMessage);
      const message = messages[index];
      if (message?.role !== 'assistant') continue;
      list(message.a2ui_surfaces, 8).forEach((surface, i) => {
        const target = element('div', 'a2ui-slot');
        slot.append(target);
        mountSurface(target, surface, handlers, dismissed,
          'chat:' + (message.id || [message.ts, index, message.text].join(':')) + ':' + i);
      });
    }
  }

  async function runWorkspaceAction(action, {openCanvas, post, notify}) {
    const {receiptType, payload} = action;
    if (receiptType === 'OPEN_CANVAS') {
      await openCanvas(safeText(payload?.report_name).trim());
      return;
    }
    if (!Object.hasOwn(receiptRoutes, receiptType)) return;
    const [route, label, ...keys] = receiptRoutes[receiptType];
    const body = Object.fromEntries(keys.map((key) => [key, safeText(payload?.[key]).trim()]));
    if (!body[keys[0]] || (keys.includes('action') && !body.action)) {
      notify('动态卡片缺少操作所需字段。', true);
      return;
    }
    // Existing receipt endpoints default to automatic research in some workflows.
    // Dynamic decisions only submit the action shown in this confirmation.
    if (receiptType === 'IDEA_DECISION' || receiptType === 'SYNERGY_PROMOTE') body.auto_research = false;
    if (receiptType === 'SYNERGY_PROMOTE' && !body.mode) body.mode = 'SELF_ITERATION';
    const details = keys.filter((key) => body[key]).map((key) =>
      key + '：' + body[key].replace(/[\u0000-\u001f\u007f\u202a-\u202e\u2066-\u2069]/g, ' ')
    ).join('\n');
    if (!window.confirm(label + '\n' + details)) return;
    try {
      const result = await post(route, body);
      if (result?.ok) notify(label + '已提交。');
    } catch (error) {
      notify(label + '失败：' + error.message, true);
    }
  }

  window.WBA2UI = Object.freeze({
    renderSurface, ALLOWED_TYPES, mountSurface, mountMessageSurfaces, runWorkspaceAction,
  });
})();
