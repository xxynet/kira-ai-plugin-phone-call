/** In-page session selection with native dialog focus containment and dismissal. */
export class SessionPicker {
  constructor(translate) {
    this.t = translate
    this.sessions = []
    this.value = ''
    this.trigger = document.getElementById('session-select')
    this.dialog = document.getElementById('session-modal')
    this.list = document.getElementById('session-list')
    this.trigger.addEventListener('click', () => {
      if (this.trigger.disabled) return
      this.dialog.showModal()
      this.trigger.setAttribute('aria-expanded', 'true')
      const index = this.sessions.findIndex(session => session.id === this.value)
      this.list.children[Math.max(0, index)]?.focus()
    })
    document.getElementById('btn-close-sessions').addEventListener('click', () => this.close())
    this.dialog.addEventListener('click', event => {
      if (event.target !== this.dialog) return
      const bounds = this.dialog.getBoundingClientRect()
      if (event.clientX < bounds.left || event.clientX > bounds.right
        || event.clientY < bounds.top || event.clientY > bounds.bottom) this.close()
    })
    this.dialog.addEventListener('close', () => this.trigger.setAttribute('aria-expanded', 'false'))
  }

  close() {
    if (this.dialog.open) this.dialog.close()
  }

  setDisabled(disabled) {
    this.trigger.disabled = disabled
    if (disabled) this.close()
  }

  setSessions(sessions) {
    this.sessions = sessions
    if (!sessions.some(session => session.id === this.value)) this.value = ''
    this.render()
  }

  render() {
    const selected = this.sessions.find(session => session.id === this.value)
    document.getElementById('session-value').textContent = selected
      ? (selected.title ? selected.title + ' · ' : '') + selected.id
      : this.t(this.sessions.length ? 'selectSession' : 'noSessions')
    document.getElementById('session-empty').hidden = this.sessions.length > 0
    this.list.replaceChildren()
    for (const session of this.sessions) {
      const button = document.createElement('button')
      button.type = 'button'
      button.className = 'session-option'
      button.setAttribute('aria-pressed', String(session.id === this.value))
      const title = document.createElement('span')
      title.className = 'session-option-title'
      title.textContent = session.title || session.id
      button.append(title)
      if (session.title) {
        const detail = document.createElement('span')
        detail.className = 'session-option-detail'
        detail.textContent = session.id
        button.append(detail)
      }
      button.addEventListener('click', () => {
        if (this.trigger.disabled) return
        this.value = session.id
        this.render()
        this.close()
      })
      this.list.append(button)
    }
  }
}
