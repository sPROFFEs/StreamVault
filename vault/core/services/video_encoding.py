"""FFmpeg filters and optional hardware encoder arguments."""


HDR_TRANSFERS = {'smpte2084', 'arib-std-b67'}
SDR_COLOR_ARGS = ('-color_trc', 'bt709', '-color_primaries', 'bt709', '-colorspace', 'bt709')
LIVE_DOWNSCALE = 'scale=1920:1080:force_original_aspect_ratio=decrease:force_divisible_by=2'


def sdr_tonemap_filter(tracks):
    if tracks.get('video_color_transfer') not in HDR_TRANSFERS:
        return ''
    linearize = 'zscale=transfer=linear:npl=100'
    unspecified = {None, '', 'unknown', 'unspecified'}
    if tracks.get('video_color_primaries') in unspecified:
        linearize += ':primariesin=bt2020'
    if tracks.get('video_color_space') in unspecified:
        linearize += ':matrixin=bt2020nc'
    return (linearize + ',format=gbrpf32le,zscale=primaries=bt709,'
            'tonemap=tonemap=mobius:desat=2,zscale=transfer=bt709:matrix=bt709:range=limited')


def hardware_h264(backend, device, *, downscale=False, tonemap=''):
    filters = ','.join(part for part in (LIVE_DOWNSCALE if downscale else '', tonemap, 'format=nv12') if part)
    color = SDR_COLOR_ARGS if tonemap else ()
    if backend == "nvenc":
        return [], ["-vf", filters, "-c:v", "h264_nvenc", "-preset", "p3",
                    "-tune", "ll", "-cq", "24", "-maxrate", "6M", "-bufsize", "6M", *color]
    if backend == "qsv":
        return ["-init_hw_device", f"vaapi=sv:{device}", "-init_hw_device", "qsv=qs@sv", "-filter_hw_device", "qs"], [
            "-vf", filters + ",hwupload=extra_hw_frames=64", "-c:v", "h264_qsv",
            "-preset", "veryfast", "-global_quality", "24", "-maxrate", "6M", "-bufsize", "6M", *color]
    if backend == "vaapi":
        return ["-init_hw_device", f"vaapi=sv:{device}", "-filter_hw_device", "sv"], [
            "-vf", filters + ",hwupload", "-c:v", "h264_vaapi", "-qp", "24", "-bf", "0", *color]
    return None
