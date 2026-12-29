// Keep the screenshots and all download links usable without JavaScript.
const switcher = document.querySelector('.switch')
const views = [...switcher.querySelectorAll('button')]

function showView(selected) {
  for (const button of views) {
    const active = button === selected
    button.setAttribute('aria-pressed', String(active))
    document.getElementById(button.getAttribute('aria-controls')).hidden = !active
  }
}

for (const button of views) {
  button.addEventListener('click', () => {
    showView(button)
    document.getElementById(button.getAttribute('aria-controls')).classList.add('selected')
  })
}
showView(views[0])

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
const status = document.getElementById('check-result')

if (window.crypto?.subtle && window.File?.prototype.arrayBuffer) {
  document.getElementById('verify').hidden = false
  input.addEventListener('change', async () => {
    const [file] = input.files
    if (!file) return
    input.disabled = true
    status.textContent = '正在核对 SHA-256…'
    try {
      // Reject large or unrelated files before allocating any memory for them.
      let matches = false
      if (file.size === 19785011) {
        const digest = await crypto.subtle.digest('SHA-256', await file.arrayBuffer())
        const hex = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
        matches = hex === expectedSHA256
      }
      status.textContent = matches
        ? '校验一致。文件与 GitHub 发布的 0.1.0 安装包相符。'
        : '文件与 0.1.0 安装包不符，请停止安装，检查版本和下载来源。'
    } catch {
      status.textContent = '无法读取或校验文件，请重新选择或按说明手动校验。'
    } finally {
      input.value = ''
      input.disabled = false
    }
  })
}
