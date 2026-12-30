# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
#
# CUDA 12.x is the last to support Pascal cards (sm_60: Quadro GP100); it takes g++ up to 14.
CUDA ?= /opt/cuda-12.9
HOSTCXX ?= g++-14

libwifi_sym.so: wifi_sym.cu ../../ad9361/gpu/ad9361_kernels.h
	$(CUDA)/bin/nvcc -ccbin $(HOSTCXX) -O3 -gencode arch=compute_60,code=[sm_60,compute_60] -shared -Xcompiler -fPIC \
	    -o $@ wifi_sym.cu -L$(CUDA)/lib -lcublas -Xlinker -rpath -Xlinker $(CUDA)/lib

clean:
	rm -f libwifi_sym.so
