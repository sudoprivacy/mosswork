package main

import "github.com/wailsapp/wails/v3/pkg/application"

func desktopSingleInstanceOptions(windowReady <-chan struct{}, restore func()) *application.SingleInstanceOptions {
	return &application.SingleInstanceOptions{
		// Keep the identity stable across versions and installation paths.
		UniqueID: "com.sudoprivacy.mosswork",
		OnSecondInstanceLaunch: func(_ application.SecondInstanceData) {
			// The native lock is acquired before windows exist. A quick second
			// launch must wait for startup before restoring the existing window.
			<-windowReady
			restore()
		},
	}
}
