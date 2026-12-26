"""Looking at ops: /snapshot images, /sample pixel grids, /chop data, and /job for captures that
run across frames."""
import time

from bridge_core import (
	BridgeError, _IMAGE_MIME_TYPES, _bool_param, _fail_job, _finish_job, _first_param, _get_par,
	_job_status, _new_job, _ok_json, _resolve_op,
)
from bridge_state import _JOBS, _JOB_TTL


def _chop_data(chop, max_samples=100):
	"""Most-recent max_samples samples of every channel in a CHOP, plus rate/count metadata."""
	n = min(chop.numSamples, max_samples) if max_samples else chop.numSamples
	start = chop.numSamples - n
	channels = {}
	for c in chop.chans():
		channels[c.name] = [c[i] for i in range(start, chop.numSamples)]
	return {
		'numChans': chop.numChans,
		'numSamples': chop.numSamples,
		'samplesReturned': n,
		'rate': chop.rate,
		'channels': channels,
	}


def _snapshot_top(top, filetype='.png', quality=1.0):
	"""Render a TOP's current frame to an in-memory image (no disk write) via TOP.saveByteArray().
	Returns (bytearray, mimeType)."""
	if filetype not in _IMAGE_MIME_TYPES:
		raise ValueError(f"unsupported snapshot format '{filetype}'. Supported: {sorted(_IMAGE_MIME_TYPES)}")
	data = top.saveByteArray(filetype, quality=quality)
	return data, _IMAGE_MIME_TYPES[filetype]


def _fit_size(target, size):
	"""(w, h) with the longest side = size, keeping a TOP's aspect (square for other families)."""
	longest = int(size or 512)
	if target.isTOP and target.width and target.height:
		scale = longest / max(target.width, target.height)
		return max(1, round(target.width * scale)), max(1, round(target.height * scale))
	return longest, longest


def _capture_op(target, bridge_comp, size):
	"""(op to save, cleanup or None, needs_frames). TOPs render now: natively, or resampled by a
	shared selectTOP when `size` is set. Any other family renders through its own opviewerTOP,
	which only draws after a real cook cycle (same frame = blank white), so it needs frames."""
	if target.isCOMP:
		# What the editor tile shows: the COMP's Operator Viewer target, else its first Out TOP.
		shown = target.par.opviewer.eval() if getattr(target.par, 'opviewer', None) is not None else None
		if shown is None:
			outs = sorted(target.findChildren(type=outTOP, depth=1), key=lambda o: o.digits or 0)
			shown = outs[0] if outs else None
		if shown is not None and shown.isTOP:
			target = shown
	if target.isTOP and not size:
		return target, None, False
	w, h = _fit_size(target, size)
	if target.isTOP:
		resize = bridge_comp.op('_snapshot_resize') or bridge_comp.create(selectTOP, '_snapshot_resize')
		resize.nodeX, resize.nodeY, resize.viewer = 600, -400, False
		resize.par.top = target
		resize.par.outputresolution = 'custom'
		resize.par.resolutionw, resize.par.resolutionh = w, h

		def cleanup_resize():	# don't leave it in the COMP (it would be saved into the .tox)
			if resize.valid:
				resize.destroy()
		return resize, cleanup_resize, False
	viewer = bridge_comp.create(opviewerTOP, f'_snapshot_view{int(time.time() * 1000) % 1000000}')
	viewer.nodeX, viewer.nodeY, viewer.viewer = 750, -400, False
	viewer.par.opviewer = target
	viewer.par.outputresolution = 'custom'
	viewer.par.resolutionw, viewer.par.resolutionh = w, h

	def cleanup():
		if viewer.valid:
			viewer.destroy()
	return viewer, cleanup, True


def _save_image(capture, target, filetype, quality, force=True):
	if force:
		if target.valid:
			target.cook(force=True)
		if capture is not target:
			capture.cook(force=True)
	return _snapshot_top(capture, filetype, quality)


def _route_snapshot(request, response, pars, webServerDAT, **_):
	"""Image of any op: TOP pixels now; COMP/SOP/CHOP/DAT/POP viewers (or frames=N, delay=D) as a
	background job -- the response is {jobId}, and /job?id=...&frame=0 returns the image.
	size=N caps the longest side; interval=K frames between grid frames."""
	target = _resolve_op(_first_param(pars, 'path'))
	size = _first_param(pars, 'size')
	size = int(size) if size else None
	filetype = _first_param(pars, 'format', '.png').lower()
	if not filetype.startswith('.'):
		filetype = '.' + filetype	# accept png as well as .png
	if filetype not in _IMAGE_MIME_TYPES:
		raise BridgeError(f"unsupported format '{filetype}'", code='invalid_format', validValues=sorted(_IMAGE_MIME_TYPES))
	quality = float(_first_param(pars, 'quality', '1.0'))
	frames = int(_first_param(pars, 'frames', '0'))
	delay = int(_first_param(pars, 'delay', '0'))
	capture, cleanup, needs_frames = _capture_op(target, webServerDAT.parent(), size)
	if not (frames > 0 or delay > 0 or needs_frames):
		try:
			data, mime = _save_image(capture, target, filetype, quality, force=_bool_param(pars, 'force', True))
			data = bytearray(data)	# copy out before the helper TOP that produced it is destroyed
		finally:
			if cleanup:
				cleanup()
		response['statusCode'] = 200
		response['statusReason'] = 'OK'
		response['content-type'] = mime
		response['data'] = data
		return
	frames = max(1, min(frames or 1, 16))
	interval = max(1, int(_first_param(pars, 'interval', '5')))
	delay = max(delay, 5 if needs_frames else 0)	# an opviewerTOP shows the op ~3 frames after it's pointed at it
	try:
		job = _new_job('snapshot', expected_frames=delay + frames * interval)
	except BridgeError:
		if cleanup:
			cleanup()
		raise

	def grab(i, attempt=0):
		try:
			if job['status'] != 'running':
				return
			if needs_frames:
				# A fresh opviewerTOP draws nothing (all-zero RGBA) for ~3-10 frames; keep checking.
				capture.cook(force=True)
				arr = capture.numpyArray()
				if arr is None or float(arr[..., 3].max()) == 0.0:
					if attempt < 30:
						run(grab, i, attempt + 1, delayFrames=2)
						return
					job['warning'] = (f"{target.path}'s viewer drew nothing after 60 frames -- e.g. a Base COMP "
						"with no Operator Viewer set and no Out TOP shows an empty tile")
			data, mime = _save_image(capture, target, filetype, quality, force=not needs_frames)
			job['images'].append(bytearray(data))
			job['mime'] = mime
			if len(job['images']) >= frames:
				_finish_job(job)
		except Exception as e:
			_fail_job(job, e)
		finally:
			if cleanup and job['status'] != 'running':
				cleanup()

	for i in range(frames):
		run(grab, i, delayFrames=delay + i * interval + 1)
	_ok_json(response, _job_status(job))


def _route_sample(request, response, pars, **_):
	"""Numbers instead of a picture: an NxN grid of RGBA samples from a TOP plus per-channel
	min/max/mean and NaN/Inf counts (?path&grid=8), or one pixel (?path&u=0.5&v=0.5, TD UV,
	origin bottom-left). Cheap check for blank, black, NaN or saturated output."""
	import numpy as np
	target = _resolve_op(_first_param(pars, 'path'))
	if not target.isTOP:
		raise BridgeError(f"'{target.path}' is not a TOP; /sample reads pixels (use /snapshot for other families)",
			code='wrong_family', family=target.family)
	target.cook(force=True)
	arr = target.numpyArray()	# (h, w, 4) float32, row 0 = bottom
	if arr is None:
		raise BridgeError(f"'{target.path}' has no image yet", code='no_image')
	h, w = arr.shape[:2]

	def clean(v):
		v = float(v)
		return None if v != v or v in (float('inf'), float('-inf')) else round(v, 5)

	result = {'path': target.path, 'width': w, 'height': h, 'channels': int(arr.shape[2])}
	u, v = _first_param(pars, 'u'), _first_param(pars, 'v')
	if u is not None and v is not None:
		x = min(w - 1, max(0, int(float(u) * w)))
		y = min(h - 1, max(0, int(float(v) * h)))
		result['pixel'] = {'u': float(u), 'v': float(v), 'x': x, 'y': y, 'rgba': [clean(c) for c in arr[y, x]]}
	finite = np.isfinite(arr)
	stats = {}
	for ci, name in enumerate('rgba'[:arr.shape[2]]):
		chan = arr[..., ci]
		ok = chan[finite[..., ci]]
		stats[name] = {'min': clean(ok.min()) if ok.size else None, 'max': clean(ok.max()) if ok.size else None,
			'mean': clean(ok.mean()) if ok.size else None,
			'nan': int(np.isnan(chan).sum()), 'inf': int(np.isinf(chan).sum())}
	result['stats'] = stats
	n = int(_first_param(pars, 'grid', '0') or 0)
	if n > 0:
		n = min(n, 32)
		ys = [min(h - 1, int((j + 0.5) * h / n)) for j in range(n)]
		xs = [min(w - 1, int((i + 0.5) * w / n)) for i in range(n)]
		# Rows listed top to bottom (as you'd read the image), each left to right.
		result['grid'] = [[[clean(c) for c in arr[y, x]] for x in xs] for y in reversed(ys)]
		result['gridOrder'] = 'rows top->bottom, columns left->right, values RGBA'
	_ok_json(response, result)


def _route_job(request, response, pars, **_):
	"""Status/result of a background capture job: ?id=<jobId>. Snapshot frames: &frame=<i>
	returns that image. Running jobs report waitSeconds before the next poll is useful."""
	job_id = _first_param(pars, 'id')
	job = _JOBS.get(job_id)
	if job is None:
		raise BridgeError(f"no job '{job_id}' (finished results expire after {int(_JOB_TTL)}s)", code='job_not_found',
			status=404, jobs=sorted(_JOBS))
	frame = _first_param(pars, 'frame')
	if frame is not None:
		i = int(frame)
		if i >= len(job['images']):
			raise BridgeError(f"job has {len(job['images'])} frame(s) so far", code='frame_not_ready', status=409,
				frames=len(job['images']), jobStatus=job['status'])
		response['statusCode'] = 200
		response['statusReason'] = 'OK'
		response['content-type'] = job['mime'] or 'image/png'
		response['data'] = job['images'][i]
		return
	_ok_json(response, _job_status(job))


def _fire_pulses(spec):
	"""'path:par,path:par' -> pulse each (same frame as a recording starts)."""
	fired = []
	for item in [s.strip() for s in (spec or '').split(',') if s.strip()]:
		path, _, par_name = item.rpartition(':')
		target = _resolve_op(path)
		par = _get_par(target, par_name)
		par.pulse()
		fired.append(f'{target.path}:{par.name}')
	return fired


def _route_chop(request, response, pars, **_):
	"""CHOP channel data (?path&samples=100). record=<seconds> starts a background job that
	samples every channel once per frame for that long (optionally after pulsing
	prePulse=path:par,... on the same frame) -- collect with /job."""
	target = _resolve_op(_first_param(pars, 'path'))
	if not target.isCHOP:
		raise BridgeError(f"'{target.path}' is not a CHOP (family={target.family})", code='wrong_family', family=target.family)
	record = _first_param(pars, 'record')
	if record:
		seconds = min(float(record), 30.0)
		fps = project.cookRate or 60
		total = max(1, int(round(seconds * fps)))
		names = [c.name for c in target.chans()][:64]
		job = _new_job('chop', expected_frames=total)
		job['data'] = None
		samples = {n: [] for n in names}
		fired = _fire_pulses(_first_param(pars, 'prePulse'))

		def sample(i):
			try:
				if not target.valid:
					raise RuntimeError(f'{target.path} was deleted')
				for n in names:
					c = target[n]
					samples[n].append(round(float(c.eval()), 6) if c is not None else None)
				if i + 1 >= total:
					_finish_job(job, {'path': target.path, 'frames': total, 'seconds': seconds, 'fps': fps,
						'prePulsed': fired, 'channels': samples})
			except Exception as e:
				_fail_job(job, e)

		for i in range(total):
			run(sample, i, delayFrames=i + 1)
		_ok_json(response, _job_status(job))
		return
	if _bool_param(pars, 'force', True):
		target.cook(force=True)
	max_samples = int(_first_param(pars, 'samples', '100'))
	_ok_json(response, _chop_data(target, max_samples))
