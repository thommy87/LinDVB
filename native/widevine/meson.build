# SPDX-License-Identifier: GPL-2.0-or-later
# LinDVB's Widevine decryptor (a GStreamer plugin). It contains no part of
# the Widevine CDM, which is loaded at run time (see cdmhost.cpp).
project('lindvb-widevine', 'cpp', version: '1.0',
        default_options: ['cpp_std=c++17', 'buildtype=release', 'warning_level=2'])
gst = dependency('gstreamer-1.0', version: '>=1.20')
gstbase = dependency('gstreamer-base-1.0', version: '>=1.20')
threads = dependency('threads')
cc = meson.get_compiler('cpp')
dl = cc.find_library('dl', required: false)
shared_module('gstlindvbwidevine', 'gstwidevinedec.cpp', 'cdmhost.cpp',
              dependencies: [gst, gstbase, threads, dl],
              cpp_args: ['-fvisibility=hidden'],
              install: true,
              install_dir: get_option('libdir') / 'gstreamer-1.0')
