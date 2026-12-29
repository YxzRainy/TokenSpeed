// A self-contained replay. It never connects to the desktop client or a model.
function mountPreview({ gallery, views, switcher, viewer, reducedMotion, selectView }) {
  if (!CSS.supports('width: 1cqw') || !('IntersectionObserver' in window) || !('inert' in HTMLElement.prototype)) return

  const host = gallery.parentElement
  const $ = selector => host.querySelector(selector)
  const fragment = document.querySelector('#feature-demo').content.cloneNode(true)
  for (const [id, name] of [['speed', 'dash'], ['usage', 'totals'], ['bench', 'test']]) {
    const shot = $('#' + id + ' .shot')
    shot.setAttribute('aria-hidden', 'true')
    shot.tabIndex = -1
    shot.parentElement.append(fragment.querySelector('.' + name))
  }
  $('.hint').replaceChildren(fragment.querySelector('.demo-tools'))
  gallery.classList.add('demo-live')

  // Only the five rows actually visible in images/agent.png. Earlier rows have
  // rounded rates and total tokens, so we cannot infer their exact output counts.
  const turns = [
    { time: '07:07', duration: '16.70 秒', replies: 4, total: '38.01K', rate: 84.9 },
    { time: '07:11', duration: '31.30 秒', replies: 3, total: '36.11K', rate: 55.2 },
    { time: '07:14', duration: '23.60 秒', replies: 5, total: '69.16K', rate: 77.4 },
    { time: '07:18', duration: '1 分 2 秒', replies: 3, total: '45.75K', rate: 72.7 },
    { time: '07:22', duration: '42.50 秒', replies: 4, total: '58.63K', rate: 86.6, output: 3680 },
  ]
  // The full-day snapshot in images/usage.png stays independent of the latest
  // five turns. Cached input is already included in input.
  const models = [
    ['GPT-5.4', 64, 762197, 618802, 51856],
    ['GPT-5.3-Codex', 45, 542345, 450080, 34078],
    ['GPT-5.4-Mini', 26, 302728, 251434, 16300],
  ]
  const number = value => value.toLocaleString('en-US')
  const sum = column => models.reduce((n, row) => n + row[column], 0)
  const usageRow = ([name, count, input, cached, output]) => {
    const row = document.createElement('tr')
    for (const value of [name, count, input, cached, output, input + output]) {
      row.insertCell().textContent = typeof value === 'number' ? number(value) : value
    }
    return row
  }
  const [responses, input, cached, output] = [1, 2, 3, 4].map(sum)
  $('.totals tbody').append(...models.map(usageRow))
  $('.totals tfoot').append(usageRow(['合计', responses, input, cached, output]))
  $('[data-count]').textContent = responses
  $('[data-total]').textContent = ((input + output) / 1e6).toFixed(2) + 'M'
  $('[data-input]').textContent = (input / 1e6).toFixed(2) + 'M'
  $('[data-sumout]').textContent = (output / 1e3).toFixed(2) + 'K'
  $('[data-cache]').textContent = (cached / input * 100).toFixed(1) + '%'

  const last = turns.length - 1
  const plot = $('.plot-canvas')
  const marker = $('.pen')
  const guide = $('.guide')
  const tip = $('.probe')
  const play = $('.play')
  const more = $('.more')
  const menu = $('.try')
  const rows = turns.map(turn => {
    const row = document.createElement('div')
    row.className = 'turn'
    row.innerHTML = '<b>GPT-5.4 <span><svg viewBox="0 0 12 15" aria-hidden="true"><path d="M7 0L0 9H5L4 15 12 5.7H7Z"/></svg> Fast</span></b>' +
      '<div>已完成</div><div>' + turn.time + '</div><div>' + turn.total + '</div><div>' + turn.duration + '</div><b>' + turn.rate + '</b>'
    return row
  })

  let selected = 0
  let current = reducedMotion.matches ? last : 1
  let inspecting = false
  let paused = false
  let visible = false

  // Match MetricChart.tsx. Equal spacing per completed turn, horizontal
  // control points, and an exact snap to the nearest sample, including touch.
  const x = i => i * 100 / last
  const y = i => 100 - turns[i].rate // ceiling(86.6 * 1.06) to the next ten
  function readPoint(i, inspect) {
    const turn = turns[i]
    const detail = 'GPT-5.4 · ' + turn.time
    const value = turn.rate.toFixed(1) + ' tok/s'
    const left = x(i)
    marker.style.left = guide.style.left = left + '%'
    marker.style.top = y(i) + '%'
    tip.dataset.edge = left < 45 ? 'left' : left > 55 ? 'right' : ''
    tip.firstElementChild.textContent = detail
    tip.lastElementChild.textContent = value
    guide.hidden = !inspect && current === last
    tip.hidden = !inspect
    plot.setAttribute('aria-valuenow', i + 1)
    plot.setAttribute('aria-valuetext', detail + '，' + value)
    if (inspecting !== inspect) {
      inspecting = inspect
      sync()
    }
  }
  // Hold the full range still while the replay selects earlier turns.
  function drawChart() {
    const ticks = $('.ticks')
    let line = 'M0 ' + y(0)
    for (let i = 0; i <= last; i++) {
      const tick = document.createElement('span')
      tick.style.left = x(i) + '%'
      tick.textContent = turns[i].time
      ticks.append(tick)
      if (i === 0) continue
      const dx = (x(i) - x(i - 1)) * .37
      line += ' C' + [x(i - 1) + dx, y(i - 1), x(i) - dx, y(i), x(i), y(i)].join(' ')
    }
    $('.line').setAttribute('d', line)
    plot.setAttribute('aria-valuemax', last + 1)
  }
  function renderTurn(animate = false) {
    const turn = turns[current]
    $('[data-rate]').textContent = turn.rate.toFixed(1)
    $('[data-context]').textContent = current === last ? '近 10 轮平均 71.1 tok/s' : 'GPT-5.4 Fast · ' + turn.time
    $('[data-kind]').textContent = turn.output ? '输出' : '响应次数'
    $('[data-output]').textContent = turn.output ? number(turn.output) : turn.replies + ' 次'
    $('[data-time]').textContent = turn.duration
    $('.turn-list').replaceChildren(rows[current], rows[current - 1])
    // Same selection motion as SpeedOverview and useContentMotion.
    // The chart and the numeric values themselves never interpolate.
    if (animate && !reducedMotion.matches && host.animate) {
      for (const item of [$('.meters'), $('.turn-list')]) {
        item.animate([{ transform: 'translateY(-4px)', opacity: .42 }, { transform: 'none', opacity: 1 }],
          { duration: 200, easing: 'cubic-bezier(.22,1,.36,1)' })
      }
    }
    readPoint(current, false)
  }

  function move(e) {
    const rect = plot.getBoundingClientRect()
    const i = Math.round((e.clientX - rect.left) / rect.width * last)
    readPoint(Math.max(0, Math.min(i, last)), true)
  }
  const resetPoint = () => readPoint(current, false)
  plot.addEventListener('pointerdown', move)
  plot.addEventListener('pointermove', move)
  plot.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse') resetPoint() })
  plot.addEventListener('pointercancel', resetPoint)
  plot.addEventListener('focus', () => { if (!inspecting) readPoint(current, true) })
  plot.addEventListener('blur', resetPoint)
  plot.addEventListener('keydown', e => {
    const i = Number(plot.getAttribute('aria-valuenow')) - 1
    const keys = { Home: 0, End: last, ArrowRight: i + 1, ArrowUp: i + 1, ArrowLeft: i - 1, ArrowDown: i - 1 }
    if (e.key === 'Escape') resetPoint()
    else if (Object.hasOwn(keys, e.key)) readPoint(Math.max(0, Math.min(last, keys[e.key])), true)
    else return
    e.preventDefault()
  })

  // One recorded ChatGPT subscription test, also rendered by the original
  // CodexSpeedTest component in subscription-replay.png. Only playback time
  // is compressed. The denominator is the full measured request duration.
  const test = { output: 1272, durationMs: 74615.635 }
  $('[data-bench-rate]').textContent = (test.output * 1000 / test.durationMs).toFixed(1)
  $('[data-bench-time]').textContent = (test.durationMs / 1000).toFixed(2) + ' s'
  $('[data-bench-count]').textContent = number(test.output)
  const run = $('.simulate')
  const stages = {
    connecting: ['本机订阅 · 一次长文本请求', '连接中'],
    running: ['正在生成长文本…', '停止测速'],
    stopped: ['已停止', '再测一次'],
    done: ['已完成', '再测一次'],
  }
  let stage = 'done'
  function setStage(next) {
    stage = next
    const connecting = stage === 'connecting'
    const running = stage === 'running'
    const [status, label] = stages[stage]
    $('.test').dataset.state = stage
    $('.test-result').hidden = stage !== 'done'
    $('.test-caption').textContent = status
    run.disabled = connecting
    run.querySelector('span').textContent = label
    run.querySelector('path').setAttribute('d', connecting
      ? 'M21 12a9 9 0 1 1-9-9' : running ? 'M5 5H19V19H5Z' : 'M5 2L21 12 5 22Z')
    run.setAttribute('aria-label', label + '（实测回放，不消耗额度）')
  }

  // Keep only a single clock. Store the unplayed part of each step on
  // hover, explicit pause, fullscreen viewing or a hidden browser tab.
  let timer
  let deadline = 0
  const stepDuration = 1850
  let turnDelay = stepDuration
  let testDelay = 0
  function suspend() {
    if (!timer) return
    clearTimeout(timer)
    timer = undefined
    const remaining = Math.max(0, deadline - performance.now())
    if (selected === 0) turnDelay = remaining
    else testDelay = remaining
  }
  function sync() {
    suspend()
    play.hidden = selected !== 0
    $('.demo-tools > span').textContent = selected === 2 ? '实测回放 · 不消耗额度' : '演示数据'
    const done = current === last
    play.querySelector('span').textContent = done ? '重播演示' : paused ? '继续演示' : '暂停演示'
    play.querySelector('path').setAttribute('d', done ?
      'M9.8 2a8 8 0 1 1-7.4 11l1.9-.75A5.95 5.95 0 1 0 5.1 6.6L8.5 10H1V2.5l2.65 2.65A8 8 0 0 1 9.8 2' :
      paused ? 'M4 2L18 10 4 18Z' : 'M4 3H8V17H4ZM12 3H16V17H12Z')
    if (!visible || document.hidden || viewer.open) return
    const replayTurn = selected === 0 && !done && !paused && !inspecting && menu.inert
    const replayTest = selected === 2 && (stage === 'connecting' || stage === 'running')
    if (!replayTurn && !replayTest) return
    const delay = replayTurn ? turnDelay : testDelay
    deadline = performance.now() + delay
    timer = setTimeout(() => {
      timer = undefined
      if (replayTurn) {
        current++
        turnDelay = stepDuration
        renderTurn(true)
      } else if (stage === 'connecting') {
        setStage('running')
        testDelay = 2350
      } else setStage('done')
      sync()
    }, delay)
  }
  function begin() {
    suspend()
    setStage('connecting')
    testDelay = 520
  }
  function toggleMenu(open) {
    menu.inert = !open
    more.setAttribute('aria-expanded', String(open))
    sync()
  }
  function change(index) {
    suspend()
    selected = index
    menu.inert = true
    more.setAttribute('aria-expanded', 'false')
    if (index === 2) {
      if (reducedMotion.matches) setStage('done')
      else begin()
    }
    if (inspecting) resetPoint()
    sync()
  }
  function go(index, focus) {
    selectView(index)
    focus.focus({ preventScroll: true })
  }
  function back() { go(0, selected === 1 ? $('.today') : more) }
  more.addEventListener('click', () => toggleMenu(menu.inert))
  menu.addEventListener('click', () => go(2, $('.test .back')))
  $('.today').addEventListener('click', () => go(1, $('.totals .back')))
  for (const button of host.querySelectorAll('.back')) button.addEventListener('click', back)
  document.addEventListener('pointerdown', e => {
    if (inspecting && !plot.contains(e.target)) resetPoint()
    if (!menu.inert && !more.contains(e.target) && !menu.contains(e.target)) toggleMenu(false)
  })
  document.addEventListener('focusin', e => {
    if (!menu.inert && e.target !== more && e.target !== menu) toggleMenu(false)
  })
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || e.defaultPrevented || viewer.open) return
    if (!menu.inert) {
      toggleMenu(false)
      more.focus({ preventScroll: true })
    } else if (selected && (host.contains(e.target) || switcher.contains(e.target) ||
        (visible && e.target === document.body))) back()
  })
  play.addEventListener('click', () => {
    if (current === last) {
      current = 1
      turnDelay = stepDuration
      paused = false
      renderTurn(true)
    } else paused = !paused
    sync()
  })
  run.addEventListener('click', () => {
    if (stage === 'running') setStage('stopped')
    else begin()
    sync()
  })
  $('.zoom-demo').addEventListener('click', () => {
    $('#' + views[selected].getAttribute('aria-controls') + ' .shot').click()
    sync()
  })
  viewer.addEventListener('close', sync)
  reducedMotion.addEventListener('change', () => {
    if (reducedMotion.matches) {
      suspend()
      current = last
      renderTurn()
      setStage('done')
    }
    sync()
  })
  document.addEventListener('visibilitychange', sync)
  new IntersectionObserver(([entry]) => {
    visible = entry.isIntersecting && entry.intersectionRatio >= .52
    sync()
  }, { threshold: [0, .52] }).observe(gallery)
  drawChart()
  renderTurn()
  setStage('done')
  sync()
  return change
}
