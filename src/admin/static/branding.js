// Settings → Branding: which part of the picture is shown. The server cuts it out (src/branding.py), here it is only chosen.
{
  const el = id => document.getElementById(id);
  const box = el('cropper'), stage = el('crop'), zoom = el('zoom'), file = el('picture'), back = el('picture_back'), sent = el('part'), problem = el('picture-problem');
  const SMALLEST = 1 / 8, LARGEST = 20 * 1024 * 1024, WORK = 1024, EDGE = 200, HEIGHT = 260; // the first two as on the server
  const ink = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  // A part is a square: its left and upper edge and its width, as shares of the picture's longer side.
  let picture = null, part = null, loads = 0;

  const longer = () => Math.max(picture.width, picture.height);
  const between = (low, value, high) => Math.min(Math.max(value, low), high);
  function place(x, y, side) {
    side = between(SMALLEST, side, 1);
    const at = (value, length) => { const room = length / longer() - side; return between(Math.min(0, room), value, Math.max(0, room)); };
    part = {x: at(x, picture.width), y: at(y, picture.height), side};
    zoom.value = Math.round(100 * Math.log(side) / Math.log(SMALLEST));
    draw();
  }
  function choose(x, y, side) {
    place(x, y, side);
    sent.value = [part.x, part.y, part.side].map(share => share.toFixed(4)).join();
  }
  const zoomTo = side => { side = between(SMALLEST, side, 1); choose(part.x + (part.side - side) / 2, part.y + (part.side - side) / 2, side); };

  function surface(canvas, width, height) {
    const sharp = window.devicePixelRatio || 1, pen = canvas.getContext('2d');
    canvas.width = Math.round(width * sharp); canvas.height = Math.round(height * sharp);
    pen.scale(sharp, sharp);
    pen.imageSmoothingQuality = 'high';
    return pen;
  }
  function draw() {
    if (!picture || box.hidden) return;
    const width = stage.clientWidth, pen = surface(stage, width, HEIGHT), left = (width - EDGE) / 2, top = (HEIGHT - EDGE) / 2, scale = EDGE / part.side;
    pen.fillStyle = ink('--hover');
    pen.fillRect(0, 0, width, HEIGHT);
    pen.drawImage(picture, left - part.x * scale, top - part.y * scale, picture.width / longer() * scale, picture.height / longer() * scale);
    pen.globalAlpha = .7;
    pen.fillStyle = ink('--ground');
    pen.fillRect(0, 0, width, top); pen.fillRect(0, top + EDGE, width, top); pen.fillRect(0, top, left, EDGE); pen.fillRect(left + EDGE, top, left, EDGE);
    pen.globalAlpha = 1;
    pen.strokeStyle = ink('--accent');
    pen.lineWidth = 2;
    pen.strokeRect(left - 1, top - 1, EDGE + 2, EDGE + 2);
    for (const small of box.querySelectorAll('[data-size]')) {
      const size = +small.dataset.size, cut = part.side * longer();
      small.style.width = small.style.height = `${size}px`;
      surface(small, size, size).drawImage(picture, part.x * longer(), part.y * longer(), cut, cut, 0, 0, size, size);
    }
  }

  // Where something is drawn, and whether the background is see-through.
  function content() {
    const {width, height} = picture, dots = picture.getContext('2d').getImageData(0, 0, width, height).data;
    let left = width, top = height, right = 0, bottom = 0, seeThrough = false;
    for (let y = 0, i = 3; y < height; y++) for (let x = 0; x < width; x++, i += 4) {
      if (dots[i] < 250) seeThrough = true;
      if (dots[i] > 8) { left = Math.min(left, x); right = Math.max(right, x + 1); top = Math.min(top, y); bottom = Math.max(bottom, y + 1); }
    }
    return right ? {left, top, right, bottom, seeThrough} : {left: 0, top: 0, right: width, bottom: height, seeThrough};
  }
  function around(measure, does) {
    const c = content(), side = measure(c.right - c.left, c.bottom - c.top);
    does((c.left + c.right - side) / 2 / longer(), (c.top + c.bottom - side) / 2 / longer(), side / longer());
  }
  const fill = does => around(Math.min, does), all = does => around(Math.max, does);
  const usual = does => content().seeThrough ? all(does) : fill(does); // as on the server

  const say = text => { problem.textContent = text; file.setCustomValidity(text); };
  async function load(address, then) {
    const mine = ++loads, image = new Image();
    image.src = address;
    try { await image.decode(); } catch { return mine === loads && then(false); }
    if (mine !== loads) return;
    const share = Math.min(1, WORK / Math.max(image.naturalWidth, image.naturalHeight));
    picture = document.createElement('canvas');
    picture.width = Math.max(1, Math.round(image.naturalWidth * share)); picture.height = Math.max(1, Math.round(image.naturalHeight * share));
    const pen = picture.getContext('2d', {willReadFrequently: true});
    pen.imageSmoothingQuality = 'high';
    pen.drawImage(image, 0, 0, picture.width, picture.height);
    box.hidden = false;
    then(true);
  }
  // The picture in use can be cut again. Nothing is sent until somebody moves it.
  function inUse() {
    sent.value = ''; box.hidden = true; loads++;
    if (box.dataset.whole) load(box.dataset.whole, there => {
      const [x, y, side] = box.dataset.part.split(',').map(Number);
      if (there) side ? place(x, y, side) : usual(place);
    });
  }
  file.addEventListener('change', () => {
    const chosen = file.files[0];
    say('');
    if (!chosen) return inUse();
    if (back) back.checked = false;
    box.hidden = true; sent.value = '';
    if (chosen.size > LARGEST) return say('This file is larger than 20 MB. Choose a smaller one.');
    const address = URL.createObjectURL(chosen);
    load(address, there => {
      URL.revokeObjectURL(address);
      there ? usual(choose) : say("This can't be read as a picture. Choose a PNG, JPEG or WebP file.");
    });
  });
  back?.addEventListener('change', () => {
    if (!back.checked) return inUse();
    file.value = ''; say(''); sent.value = ''; box.hidden = true; loads++;
  });

  zoom.addEventListener('input', () => zoomTo(SMALLEST ** (zoom.value / 100)));
  el('crop-fill').addEventListener('click', () => fill(choose));
  el('crop-whole').addEventListener('click', () => all(choose));
  let held = null;
  stage.addEventListener('pointerdown', event => { held = {x: event.clientX, y: event.clientY, part}; stage.setPointerCapture(event.pointerId); stage.classList.add('held'); });
  stage.addEventListener('pointermove', event => {
    if (held) choose(held.part.x - (event.clientX - held.x) / EDGE * held.part.side, held.part.y - (event.clientY - held.y) / EDGE * held.part.side, held.part.side);
  });
  for (const end of ['pointerup', 'pointercancel']) stage.addEventListener(end, () => { held = null; stage.classList.remove('held'); });
  stage.addEventListener('keydown', event => {
    const [x, y] = {ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1]}[event.key] || [0, 0], step = part.side * (event.shiftKey ? .1 : .02);
    if (x || y) choose(part.x + x * step, part.y + y * step, part.side);
    else if (event.key === '+' || event.key === '=') zoomTo(part.side / 1.1);
    else if (event.key === '-') zoomTo(part.side * 1.1);
    else return;
    event.preventDefault();
  });
  document.addEventListener('sauron:theme', draw);
  new ResizeObserver(draw).observe(stage);
  inUse();
}
