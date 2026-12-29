const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)')

// The dashboard stays in place underneath both detail views.
const switcher = document.querySelector('.switch')
const views = [...switcher.querySelectorAll('button')]
const gallery = document.querySelector('.gallery')
const sheets = gallery.querySelector('.sheets')

function selectView(index, animate = true) {
  if (animate && views[index].getAttribute('aria-selected') === 'true') return
  gallery.classList.toggle('switching', animate)
  gallery.classList.toggle('swapping', index > 0 && views[0].getAttribute('aria-selected') === 'false')
  // Retain the last sheet and its height while the whole surface closes.
  if (index > 0) sheets.dataset.view = views[index].getAttribute('aria-controls')
  switcher.style.setProperty('--index', index)
  views.forEach((button, i) => {
    const active = i === index
    const panel = document.getElementById(button.getAttribute('aria-controls'))
    button.tabIndex = active ? 0 : -1
    button.setAttribute('aria-selected', String(active))
    panel.toggleAttribute('inert', !active)
  })
}

const verticalTabs = matchMedia('(min-width: 960px)')
function syncOrientation() {
  switcher.setAttribute('aria-orientation', verticalTabs.matches ? 'vertical' : 'horizontal')
}
switcher.setAttribute('role', 'tablist')
syncOrientation()
verticalTabs.addEventListener('change', syncOrientation)
views.forEach((button, index) => {
  const panel = document.getElementById(button.getAttribute('aria-controls'))
  button.id = panel.id + '-tab'
  button.setAttribute('role', 'tab')
  panel.setAttribute('role', 'tabpanel')
  panel.setAttribute('aria-labelledby', button.id)
  button.addEventListener('click', () => selectView(index))
  button.addEventListener('keydown', event => {
    const key = verticalTabs.matches
      ? ({ ArrowUp: 'ArrowLeft', ArrowDown: 'ArrowRight' }[event.key] || event.key)
      : event.key
    const next = {
      ArrowLeft: (index + views.length - 1) % views.length,
      ArrowRight: (index + 1) % views.length,
      Home: 0, End: views.length - 1,
    }[key]
    if (next === undefined || event.altKey || event.ctrlKey || event.metaKey) return
    event.preventDefault()
    selectView(next)
    views[next].focus({ preventScroll: true })
  })
})
selectView(0, false)

// Only play the original upward reveal when the preview first comes into view.
if (!reducedMotion.matches && 'IntersectionObserver' in window) {
  const entrance = new IntersectionObserver(([entry]) => {
    if (!entry.isIntersecting) return
    entrance.disconnect()
    if (entry.boundingClientRect.top > 0) gallery.classList.add('arriving')
  })
  entrance.observe(gallery)
}

// The full-size anchor still works without scripting and with modifier keys.
const viewer = document.querySelector('#viewer')
if (typeof viewer.showModal === 'function') {
  const canvas = viewer.querySelector('.viewer-canvas')
  const photo = canvas.querySelector('img')
  const original = viewer.querySelector('a')
  let zoom, opener
  viewer.addEventListener('close', () => {
    if (!viewer.open && opener) opener.focus({ preventScroll: true })
  })

  function dismiss() {
    if (!viewer.open || !viewer.classList.contains('visible')) return
    viewer.classList.remove('visible')
    if (!zoom || reducedMotion.matches) {
      zoom?.cancel()
      zoom = null
      viewer.close()
      return
    }
    // Reuse the entrance timeline, even when dismissed before it settles.
    zoom.onfinish = () => {
      viewer.close()
      zoom.cancel()
      zoom = null
    }
    zoom.reverse()
  }

  window.addEventListener('popstate', () => {
    opener = null
    dismiss()
  })
  viewer.querySelector('button').addEventListener('click', dismiss)
  viewer.addEventListener('cancel', event => {
    event.preventDefault()
    dismiss()
  })
  viewer.addEventListener('click', event => {
    if (event.target === viewer) dismiss()
  })
  for (const shot of gallery.querySelectorAll('.shot')) {
    const panel = shot.closest('figure')
    const label = document.getElementById(panel.id + '-label').textContent.trim()
    const thumb = shot.querySelector('img')
    const updateImage = () => {
      const ready = thumb.naturalWidth > 0
      shot.setAttribute('aria-label', ready ? '放大查看' + label + '截图' : '打开' + label + '原图')
      shot.setAttribute('aria-haspopup', ready ? 'dialog' : 'false')
      if (ready) delete shot.dataset.message
      else shot.dataset.message = thumb.complete ? '预览未加载，点击打开原图' : '正在加载截图…'
    }
    thumb.addEventListener('load', updateImage)
    thumb.addEventListener('error', updateImage)
    updateImage()
    shot.addEventListener('click', event => {
      if (event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
      if (!thumb.naturalWidth || !viewer.animate) return
      event.preventDefault()
      if (viewer.open) return
      const from = thumb.getBoundingClientRect()
      viewer.querySelector('strong').textContent = label
      original.href = shot.href
      photo.alt = thumb.alt
      const width = Number(thumb.getAttribute('width'))
      const height = Number(thumb.getAttribute('height'))
      viewer.style.setProperty('--ratio', width / height)
      viewer.style.setProperty('--max-width', Math.min(1440, Math.max(1080, width)) + 'px')
      photo.width = width
      photo.height = height
      photo.src = thumb.currentSrc
      // Keep the loaded thumbnail visible until the original is ready.
      if (thumb.currentSrc !== shot.href) {
        const full = new Image()
        full.src = shot.href
        full.decode().then(() => {
          if (viewer.open && original.href === full.src) photo.src = full.src
        }).catch(() => { /* Keep the existing image and its original link. */ })
      }
      opener = shot
      viewer.showModal()
      // With touch, keep the part tapped under the same relative point.
      const fraction = (point, edge, length) =>
        event.detail ? Math.max(0, Math.min(1, (point - edge) / length)) : 0
      canvas.scrollLeft = (canvas.scrollWidth - canvas.clientWidth) * fraction(event.clientX, from.left, from.width)
      canvas.scrollTop = (canvas.scrollHeight - canvas.clientHeight) * fraction(event.clientY, from.top, from.height)
      const to = viewer.getBoundingClientRect()
      viewer.classList.add('visible')
      if (reducedMotion.matches) return
      const x = from.left + from.width / 2 - to.left - to.width / 2
      const y = from.top + from.height / 2 - to.top - to.height / 2
      const scale = Math.min(.97, Math.max(.65, from.height / to.height))
      zoom = viewer.animate([
        { transform: `translate(${x}px, ${y}px) scale(${scale})`, opacity: 0 },
        { transform: 'none', opacity: 1 },
      ], { duration: 300, easing: 'cubic-bezier(.31,.03,.23,1)' })
    })
  }
}

// Reuse the exact rendered artwork as a mask, without fetching another size.
const mark = document.querySelector('.art img')
function matchReflection() {
  document.querySelector('.reflection').style.setProperty('--mask', `url("${mark.currentSrc}")`)
}
mark.addEventListener('load', matchReflection)
if (mark.complete && mark.naturalWidth) matchReflection()

// Keep <details> open until the last closing frame. Native disclosure hides
// the content immediately on some WebKit versions. Reversing the same animation
// also preserves position when a second activation interrupts the first.
for (const item of document.querySelectorAll('details')) {
  const summary = item.querySelector('summary')
  const answer = item.querySelector('.answer')
  let motion
  summary.addEventListener('click', event => {
    if (motion) {
      event.preventDefault()
      item.classList.toggle('closing')
      answer.inert = item.classList.contains('closing')
      motion.reverse()
      return
    }
    if (reducedMotion.matches || !answer.animate) return
    event.preventDefault()
    const closing = item.open
    item.open = true
    item.classList.toggle('closing', closing)
    answer.inert = closing
    const duration = Math.min(340, 215 + answer.offsetHeight * .5)
    motion = answer.animate([
      { gridTemplateRows: '0fr', opacity: 0, transform: 'translateY(-5px)' },
      { gridTemplateRows: '1fr', opacity: 1, transform: 'translateY(0)' },
    ], { duration, easing: 'cubic-bezier(.36, 0, .27, 1)', fill: 'both' })
    if (closing) {
      motion.currentTime = duration
      motion.reverse()
    }
    motion.onfinish = () => {
      if (motion.playState !== 'finished') return
      item.open = !item.classList.contains('closing')
      item.classList.remove('closing')
      answer.inert = false
      motion.cancel()
      motion = null
    }
  })
}

// Use visible sections for the current link, including restored scroll positions.
if ('IntersectionObserver' in window) {
  const header = document.querySelector('header')
  const links = [...document.querySelectorAll('.links a')]
  const sections = links.map(link => document.querySelector(link.hash))
  const footer = document.querySelector('footer')
  let observer
  let line
  function update() {
    const positions = sections.map(section => section.getBoundingClientRect().top)
    const atEnd = footer.getBoundingClientRect().bottom <= innerHeight + 3
    let current = -1
    positions.forEach((top, index) => {
      if (top <= line) current = index
    })
    // Tall windows can put two anchors at the same final scroll position.
    if (atEnd && scrollY > 0) {
      const requested = links.findIndex(link => link.hash === location.hash)
      current = requested >= 0 && positions[requested] >= header.offsetHeight - 20
        ? requested : links.length - 1
    }
    links.forEach((link, i) => {
      if (i === current) link.setAttribute('aria-current', 'location')
      else link.removeAttribute('aria-current')
    })
  }
  function trackLocation() {
    line = Math.min(360, Math.round(innerHeight * .38))
    observer?.disconnect()
    observer = new IntersectionObserver(update, { rootMargin: `0px 0px ${line - innerHeight}px` })
    sections.forEach(section => observer.observe(section))
  }
  trackLocation()
  window.addEventListener('resize', trackLocation)
  window.addEventListener('hashchange', update)
  // The final scroll position is rounded to whole pixels by some browsers.
  new IntersectionObserver(update, { threshold: .98 }).observe(footer)
  new IntersectionObserver(([entry]) => {
    header.classList.toggle('raised', !entry.isIntersecting)
  }, { rootMargin: '-78px 0px 0px' }).observe(document.querySelector('.platform'))
}

// GitHub serves the DMG as an attachment. Leave the install steps in view.
document.querySelector('.primary').addEventListener('click', event => {
  if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return
  const guide = document.getElementById('install')
  guide.focus({ preventScroll: true })
  guide.scrollIntoView({ block: 'start' })
})

// Pin the expected digest to the v0.1.0 arm64 release. No file data leaves the browser.
const expectedSHA256 = '5e8b8dd28be89f5ed3ef69787d6a23cf6c4765cc041d96ba7121516362cc7d8d'
const input = document.getElementById('file')
const result = document.getElementById('check-result')

function report(state, message) {
  result.dataset.state = state
  result.querySelector('use').setAttribute('href', 'images/icons.svg?v=2#' + state)
  result.querySelector('span').textContent = message
}

if (window.crypto?.subtle && window.File?.prototype.arrayBuffer) {
  document.getElementById('verify').hidden = result.hidden = false
  let attempt = 0
  input.addEventListener('change', async () => {
    const [file] = input.files
    if (!file) return
    const ticket = ++attempt
    input.value = ''
    // Accept another file without losing focus. Only the latest choice
    // may update the result. Avoid flashing a spinner on fast local checks.
    const pending = setTimeout(() => {
      if (ticket === attempt) report('working', '正在核对 SHA-256…')
    }, 100)
    try {
      let matches = false
      if (file.size === 19785011) {
        const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
        const hex = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
        matches = hex === expectedSHA256
      }
      if (ticket !== attempt) return
      if (matches) report('success', '校验一致。文件与 0.1.0 安装包相符。')
      else report('error', '与 0.1.0 安装包不符，请停止安装。')
    } catch {
      if (ticket === attempt) report('error', '无法读取文件，请重试或手动校验。')
    } finally {
      clearTimeout(pending)
    }
  })
}
