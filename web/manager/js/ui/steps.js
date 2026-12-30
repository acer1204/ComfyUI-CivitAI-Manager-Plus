// The history of the browser. "Back" closes the top layer and stays in the place below it.
//
// Above the entry of the page lies one entry for every open layer, with the same address and {layers: how many} as its state.
// followLayers({count(), close()})   once, by layers.js: how many are open, and close the top one
// layersChanged()                    one was opened or closed
// goTo(address, show)                another place of the page: one step, below the layers that are open. show() draws it
// leaveTo(address)                   closes all layers first: for the messages, which lie above them
// setAddress(address)                the same place has another address now; no step

let layers = null;
// history.go() is on its way: the present entry is not the one it was called from any more.
let leaving = false;
// {from, to}: the entry of the page gets this address when the layers above it are closed
let later = null;

const above = () => history.state?.layers || 0;

export function followLayers(open) {
  layers = open;
  layersChanged(); // after a reload the entries of the old layers are still there
}

export function layersChanged() {
  if (leaving) return;
  const open = layers.count();
  const extra = above() - open;
  for (let n = above() + 1; n <= open; n += 1) history.pushState({ layers: n }, "");
  if (extra > 0) {
    leaving = true;
    history.go(-extra);
  }
}

addEventListener("popstate", () => {
  const byUser = !leaving;
  leaving = false;
  // Back, or a link to another place, above which nothing may stay open.
  if (byUser) while (layers.count() > above()) layers.close();
  if (!above() && later) {
    if (location.hash === later.from) history.replaceState(null, "", later.to);
    later = null;
  }
  layersChanged();
});

export function goTo(address, show) {
  if (leaving) {
    addEventListener("popstate", () => goTo(address, show), { once: true });
    return;
  }
  later = null;
  if (location.hash !== address) {
    if (above()) history.replaceState(null, "", address);
    else history.pushState(null, "", address);
    layersChanged();
  }
  show();
}

export function leaveTo(address) {
  while (layers.count()) layers.close();
  layersChanged(); // now, so that goTo waits until the steps of the layers are taken back
  goTo(address, () => dispatchEvent(new Event("hashchange")));
}

export function setAddress(address) {
  if (above()) later = { from: location.hash, to: address };
  else history.replaceState(null, "", address);
}
