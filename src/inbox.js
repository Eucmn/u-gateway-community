// U Gateway Community · In-memory inbox, with no transport dependency.
(() => {
  'use strict';

  function element(tag, cls, text) {
    const node = document.createElement(tag);
    node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function action(css, label, handler) {
    const node = element('button', css, label);
    node.type = 'button';
    node.addEventListener('click', handler);
    return node;
  }

  function normalize(records) {
    if (!Array.isArray(records)) throw new TypeError('消息必须为数组');
    const ids = new Set();
    return records.map(item => {
      if (!item || typeof item.id !== 'string' || !item.id.trim() || ids.has(item.id)) {
        throw new TypeError('每条消息需要唯一的非空字符串 id');
      }
      ids.add(item.id);
      return {
        id: item.id, title: String(item.title || '通知'),
        time: String(item.time ?? ''), body: String(item.body ?? ''), read: item.read === true
      };
    });
  }

  class CommunityInbox extends HTMLElement {
    #records = [];
    #dialog;
    #bell;
    #current = null;
    #offset = 0;
    #origin;

    connectedCallback() {
      if (this.#dialog) return;
      this.#bell = action('ugi-bell', '', () => this.open());
      // Fixed icon only. Message data always goes through textContent.
      this.#bell.innerHTML = '<svg viewBox="0 0 24 24" width="21" height="21" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.7" aria-hidden="true"><path d="M18 9a6 6 0 0 0-12 0c0 6-2.5 6.5-2.5 8h17C20.5 15.5 18 15 18 9ZM10 20a2.5 2.5 0 0 0 4 0"/></svg>';
      this.#dialog = element('dialog', 'ugi-modal');
      this.#dialog.addEventListener('close', () => {
        if (this.#dialog.open) return;
        this.#current = null;
        if (this.#origin?.isConnected) this.#origin.focus({preventScroll: true});
        this.#origin = null;
      });
      this.append(this.#bell, this.#dialog);
      this.#badge();
    }

    set messages(records) {
      this.#records = normalize(records);
      this.#badge();
      if (this.#dialog?.open) this.#list();
    }

    get messages() { return this.#records.map(item => ({...item})); }

    get unread() { return this.#records.filter(item => !item.read).length; }

    open(id) {
      if (!this.isConnected) throw new Error('请先把 u-inbox 放入页面');
      const item = id == null ? null : this.#records.find(entry => entry.id === id);
      if (id != null && !item) return false;
      if (!this.#dialog.open) {
        this.#origin = document.activeElement;
        this.#offset = 0;
      }
      if (item) this.#detail(item);
      else this.#list();
      if (!this.#dialog.open) this.#dialog.showModal();
      return true;
    }

    close() { this.#dialog?.close(); }

    #badge() {
      if (!this.#bell) return;
      const count = this.unread;
      this.#bell.toggleAttribute('data-unread', count > 0);
      this.#bell.setAttribute('aria-label', count ? '站内信，未读 ' + count + ' 条' : '站内信');
    }

    #mark(records) {
      const changed = records.filter(item => !item.read);
      if (!changed.length) return;
      for (const item of changed) item.read = true;
      this.#badge();
      this.dispatchEvent(new CustomEvent('inbox-read', {
        bubbles: true, detail: {ids: changed.map(item => item.id), unread: this.unread}
      }));
    }

    #header(title, control) {
      const head = element('div', 'ugi-head');
      const label = element('h2', 'ugi-title', title);
      const close = action('ugi-close', '×', () => this.close());
      close.setAttribute('aria-label', '关闭');
      this.#dialog.setAttribute('aria-label', title);
      head.append(label);
      if (control) head.append(control);
      head.append(close);
      return head;
    }

    #list(returnTo = null) {
      this.#current = null;
      const all = action('ugi-mark', '全部已读', () => {
        this.#mark(this.#records);
        this.#list();
      });
      all.disabled = this.unread === 0;
      const list = element('div', 'ugi-list');
      let previous;
      for (const item of this.#records) {
        const row = action('ugi-entry', '', () => {
          this.#offset = list.scrollTop;
          this.#detail(item);
        });
        row.toggleAttribute('data-unread', !item.read);
        const content = element('span', 'ugi-copy');
        content.append(element('span', 'ugi-name', item.title), element('span', 'ugi-time', item.time));
        row.append(content);
        row.setAttribute('aria-label', (item.read ? '已读，' : '未读，') + item.title + '，' + item.time);
        if (returnTo === item.id) previous = row;
        list.append(row);
      }
      if (this.#records.length === 0) list.append(element('p', 'ugi-empty', '还没有消息。'));
      this.#dialog.replaceChildren(this.#header('站内信', all), list);
      if (previous) list.scrollTop = this.#offset;
      if (this.#dialog.open) (previous || this.#dialog.querySelector('.ugi-close')).focus();
    }

    #detail(item) {
      this.#current = item.id;
      const content = element('div', 'ugi-content');
      content.tabIndex = 0;
      content.setAttribute('role', 'region');
      content.setAttribute('aria-label', '消息内容');
      content.append(element('span', 'ugi-time', item.time), element('p', 'ugi-text', item.body));
      const footer = element('div', 'ugi-foot');
      footer.append(action('ugi-back', '返回', () => this.#list(this.#current)));
      const head = this.#header(item.title);
      this.#dialog.replaceChildren(head, content, footer);
      if (this.#dialog.open) head.querySelector('.ugi-close').focus();
      this.#mark([item]);
    }
  }

  if (!customElements.get('u-inbox')) customElements.define('u-inbox', CommunityInbox);
})();
