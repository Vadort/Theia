"""Briques et proxys sur GPU NVIDIA : décodage NVDEC, filtres CUDA / OpenCL, NVENC, seulement si le GPU est détecté
(essai NVENC ou OpenCL du lanceur) et la source décodable ; tout échec sur GPU est refait entièrement sur CPU, et le
CPU reste le seul mode sans GPU."""
import pytest

from mam.transcoder import gpu
from mam.transcoder.ffmpeg import Profile, proxy_args
from mam.workflows import media, media_ops


def probe(codec="h264", pix="yuv420p", duration="30"):
    return {"format": {"duration": duration}, "streams": [{"codec_type": "video", "codec_name": codec, "pix_fmt": pix}]}


def test_nvdec_mode_by_codec_pixel_format_and_duration():
    assert gpu.nvdec_mode(probe()) == "full"
    assert gpu.nvdec_mode(probe("hevc", "yuv420p10le")) == "decode"
    for codec, pix in (("mpeg2video", "yuv422p"), ("prores", "yuv422p10le"), ("dnxhd", "yuv422p"), ("h264", "yuv422p10le")):
        assert gpu.nvdec_mode(probe(codec, pix)) is None, (codec, pix)       # 4:2:2 broadcast : CPU
    assert gpu.nvdec_mode({"streams": [{"codec_type": "audio"}]}) is None
    assert gpu.worth_it(probe()) and not gpu.worth_it(probe(duration="1")) and not gpu.worth_it({"format": {}})


def test_with_hwaccel_puts_input_options_before_the_source_only():
    args = ["-ss", "1", "-i", "/w/src", "-loop", "1", "-i", "/w/logo.png", "out"]
    assert gpu.with_hwaccel(args, "/w/src") == ["-ss", "1", "-hwaccel", "cuda", "-i", "/w/src", "-loop", "1", "-i",
                                                "/w/logo.png", "out"]
    assert gpu.with_hwaccel(args, "/w/src", full=True)[2:6] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    assert gpu.with_hwaccel(args, "/autre") == args                            # entrée introuvable : inchangé


def test_proxy_args_full_gpu_decode_only_and_cpu():
    p = Profile()
    full = proxy_args("s", "d", p, nvenc=True, gpu="full")
    assert full[:5] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda", "-i"]
    assert full[full.index("-vf") + 1].startswith("yadif_cuda=deint=interlaced,scale_cuda=-2:")
    assert "-pix_fmt" not in full and "-pix_fmt" in proxy_args("s", "d", p, nvenc=True)   # NV12 du GPU : 4:2:0 8 bits
    dec = proxy_args("s", "d", p, nvenc=True, gpu="decode")
    assert dec[:3] == ["-hwaccel", "cuda", "-i"] and dec[dec.index("-vf") + 1].startswith("yadif=")
    assert proxy_args("s", "d", p, gpu="full")[0] == "-i"                     # sans NVENC : jamais de GPU
    assert proxy_args("s", "d", p, nvenc=True) == proxy_args("s", "d", p, nvenc=True, gpu=None)


def _opts(**kw):
    return media.clean_transcode({"container": "mp4", "video_codec": "h264", "audio_codec": "aac", **kw})


def test_transcode_full_gpu_only_when_every_setting_has_a_cuda_equivalent():
    a = media.transcode_args("/w/source", "/w/o.mp4", _opts(resolution="720", scale_mode="height", deinterlace=True),
                             True, 2, "full")
    assert a[:4] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    assert a[a.index("-vf") + 1] == "bwdif_cuda=mode=send_frame:deint=interlaced,scale_cuda=-2:720"
    assert a[a.index("-c:v") + 1] == "h264_nvenc"
    # Bandes noires (pad) : pas d'équivalent CUDA → décodage GPU, filtres CPU.
    b = media.transcode_args("/w/source", "/w/o.mp4", _opts(resolution="720", scale_mode="fit"), True, 2, "full")
    assert b[:3] == ["-hwaccel", "cuda", "-i"] and "pad=" in b[b.index("-vf") + 1]
    # Sortie ProRes : décodage GPU, encodage CPU.
    pr = media.clean_transcode({"container": "mov", "video_codec": "prores", "audio_codec": "pcm_s24le"})
    c = media.transcode_args("/w/source", "/w/o.mov", pr, False, 2, "decode")
    assert c[:3] == ["-hwaccel", "cuda", "-i"] and c[c.index("-c:v") + 1] == "prores_ks"
    assert media.transcode_args("/w/source", "/w/o.mp4", _opts(), False, 2)[0] == "-i"


def test_hdr_to_sdr_on_opencl_only_at_the_reference_luminance():
    info = probe("hevc", "yuv420p10le")
    o = media_ops.clean_op("convert", {"color": "hdr_sdr", "output": "h264_web"})
    a = media_ops.op_args(o, "/w/source.mp4", "/w/o.mp4", "/w", info, {}, opencl=True)
    assert a[:4] == ["-init_hw_device", "opencl=tm:,device_type=gpu", "-filter_hw_device", "tm"]
    assert "tonemap_opencl=tonemap=hable" in a[a.index("-vf") + 1]
    o2 = media_ops.clean_op("convert", {"color": "hdr_sdr", "output": "h264_web", "peak": 400})
    a2 = media_ops.op_args(o2, "/w/source.mp4", "/w/o.mp4", "/w", info, {}, opencl=True)
    assert a2[0] == "-i" and "zscale=t=linear:npl=400" in a2[a2.index("-vf") + 1]       # CPU : même résultat


class Detector:
    def __init__(self, ok):
        self.ok = ok

    def status(self):
        return type("S", (), {"available": self.ok, "reason": "test"})()


class FakeRunner(media.MediaRunner):
    """Seules _ff (enregistrée) et la détection comptent ici."""
    def __init__(self, gpu_ok, fail_gpu=False):
        self.nvenc, self.opencl, self.calls, self.fail_gpu = Detector(gpu_ok), Detector(gpu_ok), [], fail_gpu

    def _ff(self, job_id, args, duration=None, lo=5, hi=95, gpu=False):
        self.calls.append((args, gpu))
        if gpu and self.fail_gpu:
            raise media.JobFailed("ne doit pas arriver") if self.fail_gpu == "job" else RuntimeError("CUDA_ERROR_OUT_OF_MEMORY")


def test_attempts_run_gpu_first_then_cpu_and_cpu_only_without_gpu(tmp_path):
    src = str(tmp_path / "source")
    r = FakeRunner(True)
    attempts = r._decode_attempts(["-i", src, "-f", "null", "-"], src, probe())
    assert [a[0] for a in attempts] == ["nvdec", "cpu"]
    assert r._ff_attempts("j", attempts) == "nvdec" and r.calls[0][1] is True and "-hwaccel" in r.calls[0][0]
    # Échec sur GPU : refait sur CPU, fichier partiel supprimé.
    r = FakeRunner(True, fail_gpu=True)
    dst = tmp_path / "out.mp4"
    dst.write_bytes(b"partiel")
    assert r._ff_attempts("j", r._decode_attempts(["-i", src, str(dst)], src, probe()), dst=str(dst)) == "cpu"
    assert [c[1] for c in r.calls] == [True, False] and not dst.exists()
    # Sans GPU détecté, ou source 4:2:2 : CPU seulement.
    assert [a[0] for a in FakeRunner(False)._decode_attempts(["-i", src], src, probe())] == ["cpu"]
    assert [a[0] for a in FakeRunner(True)._decode_attempts(["-i", src], src, probe("mpeg2video", "yuv422p"))] == ["cpu"]
    assert FakeRunner(True)._decode_mode(probe(), "off") is None                # réglage « Processeur seulement »


def test_last_attempt_error_is_raised_and_job_failures_are_not_retried(tmp_path):
    src = str(tmp_path / "source")
    r = FakeRunner(True, fail_gpu="job")
    with pytest.raises(media.JobFailed):
        r._ff_attempts("j", r._decode_attempts(["-i", src], src, probe()))
    assert len(r.calls) == 1                                                    # lanceur plein 1 h : pas de 2e essai


# --- Image gardée sur la carte : cadence, « Ajuster » sans bandes, incrustation ---------------------------------------

def _info(w=1280, h=720, **v):
    return {"streams": [{"codec_type": "video", "codec_name": "h264", "pix_fmt": "yuv420p", "width": w, "height": h,
                         "sample_aspect_ratio": "1:1", "r_frame_rate": "25/1", **v}, {"codec_type": "audio", "channels": 2}],
            "format": {"duration": "60"}}


def test_fit_stays_on_the_gpu_only_when_no_bars_are_needed():
    from mam.workflows import media
    o = media.clean_transcode({"container": "mp4", "video_codec": "h264", "resolution": "1080", "fps": "29.97"})
    assert o["scale_mode"] == "fit"
    assert media.cuda_filters(o, _info()) == ["fps=30000/1001", "scale_cuda=1920:1080", "setsar=1"]
    for bad in (_info(720, 576), _info(1440, 1080, sample_aspect_ratio="4:3"), _info(pix_fmt="yuvj420p"),
                _info(side_data_list=[{"rotation": 180}]), _info(0, 0), None):       # bandes, pixels non carrés, rotation, inconnu
        assert media.cuda_filters(o, bad) is None
    args = media.transcode_args("/w/s", "/w/d", o, True, 2, "full", _info())
    assert args[:4] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"] and "pad=" not in " ".join(args)
    assert "pad=1920:1080" in " ".join(media.transcode_args("/w/s", "/w/d", o, True, 2, "full", _info(720, 576)))


def test_convert_and_overlay_scale_on_the_gpu():
    from mam.workflows import media_ops as ops
    c = ops.clean_op("convert", {"fps": "29.97", "fps_method": "drop", "output": "h264_web"})
    a = ops.gpu_args(c, "/w/s", "/w/d", "/w", _info(), {})
    assert a[a.index("-vf") + 1] == "fps=30000/1001,scale_cuda=1920:1080,setsar=1" and "-hwaccel_output_format" in a
    assert ops.gpu_args(ops.clean_op("convert", {"fps": "29.97", "fps_method": "blend", "output": "h264_web"}),
                        "/w/s", "/w/d", "/w", _info(), {}) is None                   # images mélangées : filtre CPU
    v = ops.clean_op("overlay", {"text": "x", "bitc": True, "output": "h264_web"})
    a = ops.gpu_args(v, "/w/s", "/w/d", "/w", _info(), {"text_file": "/w/t"})
    graph = a[a.index("-filter_complex") + 1]
    assert graph.endswith("format=nv12,hwupload_cuda,scale_cuda=1920:1080,setsar=1[vout]") and graph.count("drawtext") == 2
    assert "-hwaccel_output_format" not in a                                         # dessin sur CPU : images en mémoire
    assert ops.gpu_args(v, "/w/s", "/w/d", "/w", _info(720, 576), {"text_file": "/w/t"}) is None
