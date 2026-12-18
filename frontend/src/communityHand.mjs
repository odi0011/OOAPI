// Keep the sweep attached to the pointer that pressed the primary button.
// A release outside the window may never dispatch pointerup to our page.
export function handDragState(drag, event) {
  if (!drag || drag.pointerId !== event.pointerId || event.pointerType === 'touch') return 'ignore';
  return (event.buttons & 1) ? 'sweep' : 'end';
}
