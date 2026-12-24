# The decoder of libaribcaption (see README.md), loaded by lindvb/aribcap.py.
project('lindvb-aribcaption', 'c', 'cpp', version: '1.1.2',
        default_options: ['cpp_std=c++17', 'buildtype=release', 'warning_level=1'])
shared_module('aribcaption',
              'src/base/aligned_alloc.cpp', 'src/base/logger.cpp', 'src/base/md5.c',
              'src/common/caption_capi.cpp', 'src/common/context.cpp',
              'src/common/context_capi.cpp', 'src/decoder/b24_codesets.cpp',
              'src/decoder/b24_colors.cpp', 'src/decoder/b24_drcs_conv.cpp',
              'src/decoder/decoder.cpp', 'src/decoder/decoder_capi.cpp',
              'src/decoder/decoder_impl.cpp',
              include_directories: include_directories('include', 'include/aribcaption', 'src'),
              c_args: ['-DARIBCC_IMPLEMENTATION'],
              cpp_args: ['-DARIBCC_IMPLEMENTATION'],
              gnu_symbol_visibility: 'hidden',
              install: true)
