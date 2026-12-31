/** Opens a step of a step-by-step dialog by its title. Earlier steps must be complete, as for a person. */
async function openStep(dialog, title) {
  const step = dialog.getByRole('list', { name: 'Adımlar' }).getByRole('button', { name: title, exact: true })
  await step.click()
  await dialog.locator('[aria-current="step"]').filter({ hasText: title }).waitFor()
}

/** Continues with the dialog's own button, which waits for data that the step depends on. */
async function nextStep(dialog) {
  await dialog.getByRole('button', { name: 'Devam', exact: true }).click()
}

module.exports = { openStep, nextStep }
