#import <AppKit/AppKit.h>
#import <Carbon/Carbon.h>
#import <CoreGraphics/CoreGraphics.h>

#include <stdbool.h>
#include <stdint.h>

enum {
    HotkeySessionAvailable = 1 << 0,
    HotkeySessionInterrupted = 1 << 1,
    HotkeyPressed = 1 << 2,
};

static const OSType HotkeySignature = 'DsWE';

@interface DWMacEmergencyListener : NSObject {
  @public
    EventHandlerRef handler;
    EventHotKeyRef hotkey;
    uint32_t hotkeyId;
    bool keyDown;
    bool pressed;
    bool interrupted;
    bool sessionSuspended;
    bool screenSleeping;
    bool machineSleeping;
    bool screenLocked;
    NSMutableArray<id> *workspaceObservers;
}
- (void)observeWorkspace:(NSNotificationName)name;
- (void)workspaceChanged:(NSNotificationName)name;
- (void)screenChanged:(NSNotification *)notification;
@end

@implementation DWMacEmergencyListener
- (void)observeWorkspace:(NSNotificationName)name {
    NSWorkspace *workspace = NSWorkspace.sharedWorkspace;
    __weak DWMacEmergencyListener *observer = self;
    id token = [workspace.notificationCenter addObserverForName:name
                                                          object:nil
                                                           queue:NSOperationQueue.mainQueue
                                                      usingBlock:^(NSNotification *notification) {
        [observer workspaceChanged:notification.name];
    }];
    [workspaceObservers addObject:token];
}

- (void)workspaceChanged:(NSNotificationName)name {
    if ([name isEqualToString:NSWorkspaceSessionDidResignActiveNotification]) {
        sessionSuspended = true;
        interrupted = true;
    } else if ([name isEqualToString:NSWorkspaceSessionDidBecomeActiveNotification]) {
        sessionSuspended = false;
    } else if ([name isEqualToString:NSWorkspaceScreensDidSleepNotification]) {
        screenSleeping = true;
        interrupted = true;
    } else if ([name isEqualToString:NSWorkspaceScreensDidWakeNotification]) {
        screenSleeping = false;
    } else if ([name isEqualToString:NSWorkspaceWillSleepNotification]) {
        machineSleeping = true;
        interrupted = true;
    } else if ([name isEqualToString:NSWorkspaceDidWakeNotification]) {
        machineSleeping = false;
    }
}

- (void)screenChanged:(NSNotification *)notification {
    screenLocked = [notification.name isEqualToString:@"com.apple.screenIsLocked"];
    interrupted |= screenLocked;
}

- (void)dealloc {
    [NSDistributedNotificationCenter.defaultCenter removeObserver:self];
    for (id token in workspaceObservers) {
        [NSWorkspace.sharedWorkspace.notificationCenter removeObserver:token];
    }
    if (hotkey) {
        UnregisterEventHotKey(hotkey);
    }
    if (handler) {
        RemoveEventHandler(handler);
    }
}
@end

static OSStatus handleHotkey(EventHandlerCallRef next, EventRef event, void *context) {
    (void)next;
    DWMacEmergencyListener *listener = (__bridge DWMacEmergencyListener *)context;
    EventHotKeyID id = {0};
    if (!listener->hotkey ||
        GetEventParameter(event, kEventParamDirectObject, typeEventHotKeyID, NULL,
                          sizeof(id), NULL, &id) != noErr ||
        id.signature != HotkeySignature || id.id != listener->hotkeyId) {
        return eventNotHandledErr;
    }

    bool down = GetEventKind(event) == kEventHotKeyPressed;
    listener->pressed |= down && !listener->keyDown;
    listener->keyDown = down;
    return noErr;
}

static bool isInteractiveSession(void) {
    CFDictionaryRef session = CGSessionCopyCurrentDictionary();
    if (!session) {
        return false;
    }
    // Confirm the live state before trusting any notification that suggests recovery.
    bool available = CFDictionaryGetValue(session, kCGSessionOnConsoleKey) == kCFBooleanTrue &&
                     CFDictionaryGetValue(session, kCGSessionLoginDoneKey) == kCFBooleanTrue &&
                     CFDictionaryGetValue(session, CFSTR("CGSSessionScreenIsLocked")) != kCFBooleanTrue;
    CFRelease(session);
    return available;
}

void *dw_macos_hotkey_open(bool *noSession) {
    static bool finishedLaunching = false;
    @autoreleasepool {
        *noSession = false;
        if (!NSThread.isMainThread) {
            return NULL;
        }
        CFDictionaryRef session = CGSessionCopyCurrentDictionary();
        if (!session) {
            *noSession = true;
            return NULL;
        }
        CFRelease(session);

        @try {
            NSApplication *application = NSApplication.sharedApplication;
            if (application.activationPolicy != NSApplicationActivationPolicyProhibited &&
                ![application setActivationPolicy:NSApplicationActivationPolicyProhibited]) {
                return NULL;
            }
            DWMacEmergencyListener *listener = [[DWMacEmergencyListener alloc] init];
            const EventTypeSpec events[] = {
                {kEventClassKeyboard, kEventHotKeyPressed},
                {kEventClassKeyboard, kEventHotKeyReleased},
            };
            if (InstallEventHandler(GetApplicationEventTarget(), handleHotkey,
                                    sizeof(events) / sizeof(events[0]), events,
                                    (__bridge void *)listener, &listener->handler) != noErr) {
                return NULL;
            }

            listener->workspaceObservers = [NSMutableArray array];
            for (NSNotificationName name in @[ NSWorkspaceSessionDidResignActiveNotification,
                                                NSWorkspaceSessionDidBecomeActiveNotification,
                                                NSWorkspaceScreensDidSleepNotification,
                                                NSWorkspaceScreensDidWakeNotification,
                                                NSWorkspaceWillSleepNotification,
                                                NSWorkspaceDidWakeNotification ]) {
                [listener observeWorkspace:name];
            }
            for (NSNotificationName name in @[ @"com.apple.screenIsLocked", @"com.apple.screenIsUnlocked" ]) {
                [NSDistributedNotificationCenter.defaultCenter addObserver:listener
                                                                  selector:@selector(screenChanged:)
                                                                      name:name
                                                                    object:nil
                                                        suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
            }
            if (!finishedLaunching) {
                [application finishLaunching];
                finishedLaunching = true;
            }
            return (__bridge_retained void *)listener;
        } @catch (NSException *exception) {
            (void)exception;
            return NULL;
        }
    }
}

uint32_t dw_macos_hotkey_sample(void *context) {
    DWMacEmergencyListener *listener = (__bridge DWMacEmergencyListener *)context;
    uint32_t changes = 0;
    if (!listener->sessionSuspended && !listener->screenSleeping &&
        !listener->machineSleeping && !listener->screenLocked && isInteractiveSession()) {
        changes |= HotkeySessionAvailable;
    }
    if (listener->interrupted) {
        changes |= HotkeySessionInterrupted;
        listener->interrupted = false;
    }
    if (listener->pressed) {
        changes |= HotkeyPressed;
        listener->pressed = false;
    }
    return changes;
}

int32_t dw_macos_hotkey_register(void *context, uint32_t id, bool *occupied) {
    DWMacEmergencyListener *listener = (__bridge DWMacEmergencyListener *)context;
    EventHotKeyID identifier = {HotkeySignature, id};
    OSStatus result = RegisterEventHotKey(kVK_F12, controlKey | optionKey, identifier,
                                         GetApplicationEventTarget(), kEventHotKeyExclusive,
                                         &listener->hotkey);
    *occupied = result == eventHotKeyExistsErr;
    if (result == noErr) {
        listener->hotkeyId = id;
    }
    return result;
}

void dw_macos_hotkey_unregister(void *context) {
    DWMacEmergencyListener *listener = (__bridge DWMacEmergencyListener *)context;
    if (listener->hotkey) {
        UnregisterEventHotKey(listener->hotkey);
        listener->hotkey = NULL;
    }
    listener->keyDown = false;
    listener->pressed = false;
}

bool dw_macos_hotkey_dispatch(void) {
    @autoreleasepool {
        @try {
            NSEvent *event = [NSApp nextEventMatchingMask:NSEventMaskAny
                                               untilDate:[NSDate dateWithTimeIntervalSinceNow:0.05]
                                                  inMode:NSDefaultRunLoopMode
                                                 dequeue:YES];
            if (event) {
                [NSApp sendEvent:event];
            }
            return true;
        } @catch (NSException *exception) {
            (void)exception;
            return false;
        }
    }
}

void dw_macos_hotkey_close(void *context) {
    @autoreleasepool {
        DWMacEmergencyListener *listener = (__bridge_transfer DWMacEmergencyListener *)context;
        (void)listener;
    }
}
