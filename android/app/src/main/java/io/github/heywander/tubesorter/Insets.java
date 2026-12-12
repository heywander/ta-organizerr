package io.github.heywander.tubesorter;

import android.os.Build;
import android.view.View;
import android.view.WindowInsets;

/** Keeps a screen clear of the status bar, the navigation bar, cut-outs and the keyboard. */
final class Insets {

    private Insets() {
    }

    /**
     * From Android 15 an app is drawn behind the system bars and has to step
     * out from under them itself. Older versions do it for the app, and then
     * the insets that reach this view are already zero.
     */
    static void keepClear(View view) {
        final int left = view.getPaddingLeft();
        final int top = view.getPaddingTop();
        final int right = view.getPaddingRight();
        final int bottom = view.getPaddingBottom();
        view.setOnApplyWindowInsetsListener((target, insets) -> {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
                android.graphics.Insets bars = insets.getInsets(
                        WindowInsets.Type.systemBars()
                                | WindowInsets.Type.displayCutout()
                                | WindowInsets.Type.ime());
                target.setPadding(left + bars.left, top + bars.top, right + bars.right, bottom + bars.bottom);
                return WindowInsets.CONSUMED;
            }
            return target.onApplyWindowInsets(insets);
        });
        view.requestApplyInsets();
    }
}
