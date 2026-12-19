/** Sends the browser to the assistant (or wherever the server said). Apart so that tests can replace it. */
export function sendBack(address: string): void {
  window.location.assign(address);
}
