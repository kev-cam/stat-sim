# Part of stat-sim. PolyForm Noncommercial License 1.0.0; commercial use needs a separate license (see LICENSE, COMMERCIAL.md).
libwifi_rt.so: wifi_rt.cpp wifi_baseband.h
	g++ -O3 -march=native -ffast-math -fopenmp -shared -fPIC -Wall -o $@ wifi_rt.cpp -lfftw3f -lm

clean:
	rm -f libwifi_rt.so
