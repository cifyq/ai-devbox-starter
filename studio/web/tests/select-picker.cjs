const assert = require('node:assert/strict')

function supportsSelectPicker(page) {
  return page.evaluate(() => CSS.supports('appearance: base-select') && CSS.supports('selector(select::picker(select))'))
}

async function assertOpenPicker(control) {
  const picker = await control.evaluate(select => {
    const options = [...select.options]
    const selected = options.find(option => option.selected)
    const unselected = options.find(option => !option.selected && !option.disabled)
    const style = getComputedStyle(select, '::picker(select)')
    const colors = option => {
      const { color, backgroundColor } = getComputedStyle(option)
      return [color, backgroundColor]
    }
    return {
      open: select.matches(':open'),
      appearance: style.appearance,
      radius: parseFloat(style.borderTopLeftRadius),
      selected: colors(selected),
      unselected: colors(unselected),
      rows: options.map(option => {
        const { left, right, top, width, height } = option.getBoundingClientRect()
        return {
          label: option.label,
          height,
          fitsViewport: left >= 0 && right <= window.innerWidth,
          receivesPointer: option.contains(document.elementFromPoint(left + width / 2, top + height / 2)),
        }
      }),
    }
  })
  assert.equal(picker.appearance, 'base-select', 'Use a styled picker when the browser supports it')
  assert.equal(picker.open, true, 'The select menu should be open')
  assert.ok(picker.radius > 0, 'The open menu should have rounded corners')
  assert.notDeepEqual(picker.selected, picker.unselected, 'Highlight the selected option')
  for (const row of picker.rows) {
    assert.ok(row.height >= 30 && row.fitsViewport && row.receivesPointer, `Show an accessible option row for "${row.label}"`)
  }
}

module.exports = { assertOpenPicker, supportsSelectPicker }
