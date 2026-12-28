import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import { afterMotion } from '../src/useContentMotion.ts'

// A surface can have a shorter opacity transition and a longer translation.
// Keep these tests independent of wall-clock durations and browser frame rates.
function surface(...motions: Promise<void>[]) {
  return { getAnimations: () => motions.map(finished => ({ finished })) } as unknown as Element
}

test('an exit with no animation releases its content synchronously', () => {
  let released = 0
  afterMotion(surface(), () => released++)
  afterMotion({} as Element, () => released++)
  assert.equal(released, 2)
})

test('an interrupted transition does not release the panel before the other one ends', async () => {
  const opacity = Promise.withResolvers<void>()
  const slide = Promise.withResolvers<void>()
  let released = 0
  afterMotion(surface(opacity.promise, slide.promise), () => released++)
  opacity.reject(new Error('transition cancelled'))
  await setImmediate()
  assert.equal(released, 0)
  slide.resolve()
  await setImmediate()
  assert.equal(released, 1)
})

test('reopening a panel cancels the pending cleanup from its previous exit', async () => {
  const exit = Promise.withResolvers<void>()
  let released = false
  const reopen = afterMotion(surface(exit.promise), () => { released = true })
  reopen?.()
  exit.resolve()
  await setImmediate()
  assert.equal(released, false)
})
