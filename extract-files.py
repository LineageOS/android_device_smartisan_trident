#!/usr/bin/env -S PYTHONPATH=../../../tools/extract-utils python3
#
# SPDX-FileCopyrightText: 2024 The LineageOS Project
# SPDX-License-Identifier: Apache-2.0
#

import struct

import extract_utils.tools

extract_utils.tools.DEFAULT_PATCHELF_VERSION = '0_9'

from extract_utils.fixups_blob import (
    blob_fixup,
    blob_fixups_user_type,
)
from extract_utils.fixups_lib import (
    lib_fixups,
    lib_fixups_user_type,
)
from extract_utils.main import (
    ExtractUtils,
    ExtractUtilsModule,
)

namespace_imports = [
    'device/smartisan/trident',
    'hardware/qcom-caf/common/libqti-perfd-client',
    'hardware/qcom-caf/sdm845',
    'hardware/qcom-caf/wlan',
    'vendor/qcom/opensource/commonsys-intf/display',
    'vendor/qcom/opensource/commonsys/display',
    'vendor/qcom/opensource/dataservices',
    'vendor/qcom/opensource/display',
]


def lib_fixup_vendor_suffix(lib: str, partition: str, *args, **kwargs):
    return f'{lib}_{partition}' if partition == 'vendor' else None


def pp_parse(data):
    # ParameterParser V1.1: 64-byte descriptors {id, name[48], ?, offset, size}
    for h in range(0x20, 0x100, 4):
        table, size, one, base = struct.unpack_from('<4I', data, h)
        if one == 1 and size and size % 64 == 0 and 0x30 <= table and table + size == base <= len(data):
            break
    else:
        raise ValueError('no ParameterParser V1.1 descriptor table')
    desc = {}
    for o in range(table, table + size, 64):
        (i,) = struct.unpack_from('<I', data, o)
        name = data[o + 4 : o + 52].split(b'\0')[0].decode()
        off, length = struct.unpack_from('<2I', data, o + 56)
        desc[i] = (name, base + off, length)
    return desc


def pp_nodes(desc, name):
    return [i for i in sorted(desc) if desc[i][0] == name]


def pp_modes(desc):
    # Sensor mode N: N-th streamConfiguration and the regSetting following it
    settings = pp_nodes(desc, 'regSetting')
    return [(c, min(s for s in settings if s > c)) for c in pp_nodes(desc, 'streamConfiguration')]


def pp_regs(data, desc, setting):
    # {register address: offset of its value}
    _, off, length = desc[setting]
    result = {}
    for k in range(length // 40):
        entry = struct.unpack_from('<10I', data, off + 4 + k * 40)
        if entry[3] not in desc or desc[entry[3]][0] != 'registerData':
            break
        result[entry[1]] = desc[entry[3]][1]
    return result


def pp_record(data, desc, config):
    # resolutionData record of the mode with this streamConfiguration
    (rid,) = pp_nodes(desc, 'resolutionData')
    _, off, length = desc[rid]
    pos = data.find(struct.pack('<I', config), off, off + length)
    while pos >= 0:
        if (pos - off) % 4 == 0 and 1 <= struct.unpack_from('<d', data, pos + 32)[0] <= 1000:
            return pos - 8
        pos = data.find(struct.pack('<I', config), pos + 1, off + length)
    raise ValueError('no resolutionData record for %d' % config)


def pp_capability(desc, config):
    # the capability node between this streamConfiguration and the next one
    nxt = min([c for c in pp_nodes(desc, 'streamConfiguration') if c > config], default=1 << 32)
    (cap,) = [i for i in pp_nodes(desc, 'capability') if config < i < nxt]
    return desc[cap][1]


PP_RECORD = {
    'streams': (4, '<I'), 'line_length': (12, '<I'), 'frame_length': (16, '<I'),
    'min_hblank': (20, '<I'), 'min_vblank': (24, '<I'), 'pixel_clock': (28, '<I'),
    'hbin': (32, '<I'), 'vbin': (36, '<I'), 'fps': (40, '<d'),
}
PP_STREAM = {'x': 8, 'y': 12, 'width': 16, 'height': 20}


def pp_apply(data, ops):
    desc = pp_parse(data)
    modes = pp_modes(desc)

    def regs(mode):
        return pp_regs(data, desc, modes[mode][1])

    def record(mode):
        return pp_record(data, desc, modes[mode][0])

    def copy(dst, src, size):
        data[dst : dst + size] = data[src : src + size]

    def copy_pattern(src, dst):
        # PDBlockPattern {.., .., coordinates id, ..}: values only, keep the ids
        s_off, d_off = desc[src][1], desc[dst][1]
        for k in (0, 1, 3, 4, 5, 6):
            copy(d_off + 4 * k, s_off + 4 * k, 4)
        s_c, d_c = (struct.unpack_from('<I', data, o + 8)[0] for o in (s_off, d_off))
        copy(desc[d_c][1], desc[s_c][1], desc[d_c][2])

    for op, dst, *args in ops:
        if op == 'expect':
            (values,) = args
            for field, value in values.items():
                if field in PP_RECORD:
                    pos, fmt = PP_RECORD[field]
                    assert struct.unpack_from(fmt, data, record(dst) + pos)[0] == value, (dst, field)
                else:
                    off = desc[modes[dst][0]][1] + PP_STREAM[field]
                    assert struct.unpack_from('<I', data, off)[0] == value, (dst, field)
        elif op == 'copy_mode':
            # registers, timing and stream configuration of another mode
            (src,) = args
            d_regs, s_regs = regs(dst), regs(src)
            assert set(d_regs) == set(s_regs)
            for addr, off in s_regs.items():
                copy(d_regs[addr], off, 4)
            copy(record(dst) + 12, record(src) + 12, 36)
            (_, d_off, d_len), (_, s_off, s_len) = desc[modes[dst][0]], desc[modes[src][0]]
            assert d_len == s_len
            copy(d_off, s_off, d_len)
        elif op == 'regs_from':
            # register values of another mode, all registers or only these
            src, addrs = args
            d_regs, s_regs = regs(dst), regs(src)
            for addr in d_regs if addrs is None else addrs:
                if addr in d_regs and addr in s_regs:
                    copy(d_regs[addr], s_regs[addr], 4)
                else:
                    assert addrs is not None, addr
        elif op in ('regs', 'regs16'):
            (values,) = args
            d_regs = regs(dst)
            for addr, value in values.items():
                if op == 'regs':
                    struct.pack_into('<I', data, d_regs[addr], value)
                else:
                    struct.pack_into('<I', data, d_regs[addr], value >> 8)
                    struct.pack_into('<I', data, d_regs[addr + 1], value & 0xFF)
        elif op == 'stream':
            # entry of the stream configuration: 0 image, 1 PDAF
            index, values = args
            off = desc[modes[dst][0]][1] + 32 * index
            for field, value in values.items():
                struct.pack_into('<I', data, off + PP_STREAM[field], value)
        elif op == 'stream_copy':
            index, src = args
            copy(desc[modes[dst][0]][1] + 32 * index, desc[modes[src][0]][1] + 32 * index, 32)
        elif op == 'record':
            (values,) = args
            for field, value in values.items():
                pos, fmt = PP_RECORD[field]
                struct.pack_into(fmt, data, record(dst) + pos, value)
        elif op == 'capability':
            # 0 normal, 1 high speed (kept out of normal sensor mode selection)
            (value,) = args
            struct.pack_into('<I', data, pp_capability(desc, modes[dst][0]), value)
        elif op == 'pd_copy':
            # PDAF pattern of another mode, in place: the per mode entries refer to
            # pattern nodes by id, and the parser rejects moved references
            src, width_blocks = args
            for name, size in (('PDSensorNativePatternInfo', 40), ('PDBufferBlockPatternInfo', 16)):
                (table,) = pp_nodes(desc, name)
                s_ent, d_ent = desc[table][1] + src * size, desc[table][1] + dst * size
                pattern = struct.unpack_from('<I', data, d_ent + 12)[0]
                copy_pattern(struct.unpack_from('<I', data, s_ent + 12)[0], pattern)
                copy(d_ent, s_ent, size)
                struct.pack_into('<I', data, d_ent + 12, pattern)
            (table,) = pp_nodes(desc, 'PDSensorNativePatternInfo')
            struct.pack_into('<I', data, desc[table][1] + dst * 40, width_blocks)
        else:
            raise ValueError(op)


def blob_fixup_imx363_1080p60(ctx, file, file_path, *args, **kwargs):
    # Mode 1 (3840x2160@30) becomes a non-binned 4032x2272@60 mode (Xiaomi imx363
    # mode 7), so video up to 4K is scaled down from the full sensor width instead
    # of the soft 2x2 binned 1080p modes. Drop its PDAF stream, PD processing can't
    # keep up with 60 fps. Keep the binned 2016x1512 and 1920x1080 modes out of
    # normal sensor mode selection, so video is always taken from mode 1.
    with open(file_path, 'rb') as f:
        data = bytearray(f.read())
    pp_apply(data, [
        ('expect', 1, {'streams': 2}),
        ('regs', 1, {0x0112: 0x0A, 0x0113: 0x0A, 0x0114: 0x03, 0x0220: 0x00, 0x0221: 0x11, 0x0340: 0x09, 0x0341: 0x4C, 0x0342: 0x16, 0x0343: 0xF8, 0x0381: 0x01, 0x0383: 0x01, 0x0385: 0x01, 0x0387: 0x01, 0x0900: 0x00, 0x0901: 0x11, 0x30F4: 0x01, 0x30F5: 0xF4, 0x30F6: 0x00, 0x30F7: 0x14, 0x31A0: 0x00, 0x31A5: 0x00, 0x31A6: 0x00, 0x560F: 0x64, 0x5856: 0x08, 0x58D0: 0x10, 0x734A: 0x01, 0x734F: 0x2B, 0x7441: 0x55, 0x7914: 0x03, 0x7928: 0x04, 0x7929: 0x04, 0x793F: 0x03, 0xBC7B: 0x18, 0x0344: 0x00, 0x0345: 0x00, 0x0346: 0x01, 0x0347: 0x78, 0x0348: 0x0F, 0x0349: 0xBF, 0x034A: 0x0A, 0x034B: 0x57, 0x034C: 0x0F, 0x034D: 0xC0, 0x034E: 0x08, 0x034F: 0xE0, 0x0408: 0x00, 0x0409: 0x00, 0x040A: 0x00, 0x040B: 0x00, 0x040C: 0x0F, 0x040D: 0xC0, 0x040E: 0x08, 0x040F: 0xE0, 0x0301: 0x03, 0x0303: 0x02, 0x0305: 0x04, 0x0306: 0x00, 0x0307: 0xD2, 0x0309: 0x0A, 0x030B: 0x01, 0x030D: 0x04, 0x030E: 0x01, 0x030F: 0x4D, 0x0310: 0x01, 0x0202: 0x09, 0x0203: 0x3C, 0x0224: 0x01, 0x0225: 0xF4, 0x0204: 0x00, 0x0205: 0x00, 0x0216: 0x00, 0x0217: 0x00, 0x020E: 0x01, 0x020F: 0x00, 0x0226: 0x01, 0x0227: 0x00}),
        ('stream', 1, 0, {'width': 4032, 'height': 2272}),
        ('stream', 1, 1, {'width': 4032, 'height': 568}),
        ('record', 1, {'streams': 1, 'line_length': 5880, 'frame_length': 2380, 'min_hblank': 554, 'min_vblank': 102, 'pixel_clock': 799200000, 'hbin': 1, 'vbin': 1, 'fps': 60.0}),
        ('capability', 2, 1),
        ('capability', 3, 1),
    ])
    with open(file_path, 'wb') as f:
        f.write(data)


lib_fixups: lib_fixups_user_type = {
    **lib_fixups,
    (
        'com.qualcomm.qti.dpm.api@1.0',
        'com.qualcomm.qti.imscmservice@1.0',
        'com.qualcomm.qti.imscmservice@2.0',
        'com.qualcomm.qti.imscmservice@2.1',
        'com.qualcomm.qti.imscmservice@2.2',
        'com.qualcomm.qti.uceservice@2.0',
        'com.qualcomm.qti.uceservice@2.1',
        'libmmosal',
        'vendor.qti.hardware.data.cne.internal.api@1.0',
        'vendor.qti.hardware.data.cne.internal.constants@1.0',
        'vendor.qti.hardware.data.cne.internal.server@1.0',
        'vendor.qti.hardware.data.connection@1.0',
        'vendor.qti.hardware.data.connection@1.1',
        'vendor.qti.hardware.data.dynamicdds@1.0',
        'vendor.qti.hardware.data.iwlan@1.0',
        'vendor.qti.hardware.data.qmi@1.0',
        'vendor.qti.hardware.fm@1.0',
        'vendor.qti.hardware.radio.ims@1.0',
        'vendor.qti.hardware.radio.ims@1.1',
        'vendor.qti.hardware.radio.ims@1.2',
        'vendor.qti.hardware.radio.ims@1.3',
        'vendor.qti.hardware.radio.ims@1.4',
        'vendor.qti.hardware.wifidisplaysession@1.0',
        'vendor.qti.ims.callinfo@1.0',
        'vendor.qti.ims.rcsconfig@1.0',
        'vendor.qti.imsrtpservice@2.0.so',
        'vendor.qti.imsrtpservice@2.1.so',
    ): lib_fixup_vendor_suffix,
}

blob_fixups: blob_fixups_user_type = {
    'system_ext/lib64/lib-imsvideocodec.so': blob_fixup()
        .add_needed('libgui_shim.so'),
    ('vendor/lib64/libwvhidl.so', 'vendor/lib64/mediadrm/libwvdrmengine.so'): blob_fixup()
        .add_needed('libcrypto_shim.so'),
    ('vendor/lib/libmms_gyro_vstab_auth.so', 'vendor/lib/libmms_gyro_vstab.so', 'vendor/lib/libmms_hal_vstab.so', 'vendor/lib/libmms_warper_vstab.so', 'vendor/lib/libSNPE.so', 'vendor/lib/libsnpe_loader.so', 'vendor/lib/libSuperSensorCPU.so', 'vendor/lib/libSuperSensor.so', 'vendor/lib/libHalSuperSensorServer.so', 'vendor/lib/libyuvutils_sm.so', 'vendor/lib/libarcsoft_picselfie_algorithm.so', 'vendor/lib/libarcsoft_low_light_shot.so', 'vendor/lib/libarcsoft_high_dynamic_range.so', 'vendor/lib/libarcsoft_dualcam_refocus.so', 'vendor/lib/libarcsoft_beautyshot.so', 'vendor/lib/libmmcv_sm.so', 'vendor/lib/libvideoprocess.so', 'vendor/lib/libnative-lib.so', 'vendor/lib/libarcsoft_smart_denoise.so', 'vendor/lib/libarcsoft_mpbase_sm.so', 'vendor/lib/libbeauty_momo_sm.so'): blob_fixup()
        .replace_needed('libstdc++.so', 'libstdc++_vendor.so'),
    'vendor/lib/libimgcmp_jni.so': blob_fixup()
        .remove_needed('libskia.so'),
    'vendor/lib/libmmcamera_dbg.so': blob_fixup()
        .add_needed('liblog.so'),
    'vendor/lib64/libgoodixfingerprintd_binder.so': blob_fixup()
        .add_needed('libbinder_shim.so'),
    ('vendor/lib64/vendor.goodix.hardware.fingerprintextension@1.0.so', 'vendor/lib64/com.fingerprints.extension@1.0.so', 'vendor/lib64/com.novatek.fingerprint@1.0_vendor.so', 'vendor/bin/hw/android.hardware.biometrics.fpcfingerprint@2.1-service', 'vendor/bin/hw/android.hardware.biometrics.goodixfingerprint@2.1-service', 'vendor/bin/hw/android.hardware.biometrics.nvtfingerprint@2.1-service'): blob_fixup()
        .replace_needed('libhidlbase.so', 'libhidlbase-v32.so'),
    ('vendor/lib/libmms_warper_vstab.so', 'vendor/lib/libmms_hal_vstab.so'): blob_fixup()
        .add_needed('libui_shim.so'),
    ('vendor/lib/libarcsoft_beautyshot.so', 'vendor/lib/libarcsoft_dualcam_refocus.so', 'vendor/lib64/libsns_low_lat_stream_stub.so', 'vendor/lib64/libssc_default_listener.so'): blob_fixup()
        .clear_symbol_version('remote_handle_close')
        .clear_symbol_version('remote_handle_invoke')
        .clear_symbol_version('remote_handle_open'),
    ('vendor/lib64/libsnsdiaglog.so', 'vendor/lib/libssc.so', 'vendor/lib64/libssc.so', 'vendor/lib64/sensors.ssc.so', 'vendor/bin/sensors.qti', 'vendor/lib/hw/camera.qcom.so'): blob_fixup()
        .replace_needed('libprotobuf-cpp-full.so', 'libprotobuf-cpp-full-v29.so'),
    'vendor/lib/hw/camera.qcom.so': blob_fixup()
        .clear_symbol_version('remote_handle64_close')
        .clear_symbol_version('remote_handle64_invoke')
        .clear_symbol_version('remote_handle64_open'),
    ('vendor/lib64/sensors.elliptic.so', 'vendor/lib/libarcsoft_mpbase_sm.so', 'vendor/lib/libarcsoft_smart_denoise.so', 'vendor/lib/libbeauty_momo_sm.so', 'vendor/lib/libmms_hal_vstab.so', 'vendor/lib/libmms_warper_vstab.so'): blob_fixup()
        .remove_needed('libandroid.so'),
    'vendor/lib/libtt_panorama.so': blob_fixup()
        .replace_needed('libsensor.so', 'libsensor_vendor.so'),
    'vendor/lib/hw/audio.primary.sdm845.so': blob_fixup()
        .add_needed('libprocessgroup.so')
        .replace_needed('libtinycompress_vendor.so', 'libtinycompress.so')
        .sig_replace('06 00 a0 e1  28 10 a0 e3  08 20 a0 e1  04 30 a0 e1', '06 00 a0 e1  2b 10 a0 e3  08 20 a0 e1  04 30 a0 e1')
        .sig_replace('00 00 a0 e3  65 00 52 e3  1e ff 2f 81', '00 00 a0 e3  54 00 52 e3  1e ff 2f 81'),
    ('vendor/etc/init/android.hardware.biometrics.fpcfingerprint@2.1-service.rc', 'vendor/etc/init/android.hardware.biometrics.goodixfingerprint@2.1-service.rc', 'vendor/etc/init/android.hardware.biometrics.nvtfingerprint@2.1-service.rc'): blob_fixup()
        .regex_replace('system input', 'system uhid input'),
    'vendor/lib/camera/components/com.inv.node.eis.so': blob_fixup()
        .binary_regex_replace(b'system/etc/vstab_db_0_1080p_video_30fps.config',
                              b'vendor/etc/vstab_db_0_1080p_video_30fps.config')
        .binary_regex_replace(b'system/etc/vstab_db_0_1080p_video_60fps.config',
                              b'vendor/etc/vstab_db_0_1080p_video_60fps.config')
        .binary_regex_replace(b'system/etc/vstab_db_0_4k_video_30fps.config',
                              b'vendor/etc/vstab_db_0_4k_video_30fps.config')
        .binary_regex_replace(b'system/etc/vstab_db_0_720p_video_30fps.config',
                              b'vendor/etc/vstab_db_0_720p_video_30fps.config')
        .binary_regex_replace(b'system/etc/vstab_db_1_1080p_video_30fps.config',
                              b'vendor/etc/vstab_db_1_1080p_video_30fps.config')
        .binary_regex_replace(b'system/etc/vstab_db_1_720p_video_30fps.config',
                              b'vendor/etc/vstab_db_1_720p_video_30fps.config'),
    'vendor/lib64/sensors.ssc.so': blob_fixup()
        .sig_replace('24 76 FF 97', '70 00 00 14'),
    'vendor/etc/camera/camxoverridesettings.txt': blob_fixup()
        # 60 fps from the full sensor width needs both IFEs
        .regex_replace(r'enableDualIFE=FALSE', 'enableDualIFE=TRUE')
        .regex_replace(r'systemLogEnable=FALSE\n?$', 'systemLogEnable=FALSE\nmaxNonHfrFps=60\n'),
    (
        'vendor/lib/camera/com.qti.sensormodule.ofilm_imx363.bin',
        'vendor/lib/camera/com.qti.sensormodule.sunny_imx363.bin',
    ): blob_fixup()
        .call(blob_fixup_imx363_1080p60, need_tmp_dir=False),
    'vendor/lib/hw/com.qti.chi.override.so': blob_fixup()
        # FindBestSensorMode: accept modes at least as fast as requested
        .sig_replace('40 3A B0 EE C3 3A B4',
                     '40 3A B1 EE 43 3A B4')
        # height: accept a mode 9/8 of the optimal height,
        # CameraX pairs 720p and 1080p video with a 1600x1200 preview
        .sig_replace('B9 F5 88 6F 1F D0 B9 F5 08 6F',
                     'D5 F8 00 B0 0B EB DB 0B 21 E0')
        # aspect ratio: take 16:9 modes for 4:3 previews too
        .sig_replace('00 6A 00 22 B8',
                     '00 6A 01 22 B8')
        # width: accept a mode 9/8 of the optimal width
        .sig_replace('00 B0 00 22 4F F0 00 08 00 20',
                     '00 B0 0A EB DA 0A 00 22 00 20')
        .sig_replace('DA 45 28 BF 4F F0 01 08 D9 45 08 BF 01 20 00 EA 08 00',
                     'D9 45 08 BF 01 20 DA 45 38 BF 00 20 00 BF 00 BF 00 BF')
        # best resolution: 3/4 of the optimal area is enough
        .sig_replace('2E 4F F0 00 00 08 BF 46 46 B0 45 98 BF 01 20 22 68 02 FB 09 F2 90 45 4F F0 00 02 28 BF 01',
                     '20 00 2E 08 BF 46 46 B0 45 98 BF 01 20 22 68 02 FB 09 F2 A2 EB 92 02 90 45 2C BF 01 22 00'),
}  # fmt: skip

module = ExtractUtilsModule(
    'trident',
    'smartisan',
    blob_fixups=blob_fixups,
    lib_fixups=lib_fixups,
    namespace_imports=namespace_imports,
    add_firmware_proprietary_file=True,
)

if __name__ == '__main__':
    utils = ExtractUtils.device(module)
    utils.run()
