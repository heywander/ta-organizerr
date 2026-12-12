package io.github.heywander.tubesorter;

import android.content.Context;
import android.content.SharedPreferences;

/** The one thing the app remembers: which server it talks to. */
final class Prefs {

    private static final String FILE = "tubesorter";
    private static final String SERVER = "server";

    private Prefs() {
    }

    /** The saved server origin, or null before the first connection. */
    static String server(Context context) {
        String saved = store(context).getString(SERVER, null);
        if (saved == null) {
            return null;
        }
        try {
            return ServerAddress.origin(saved);
        } catch (ServerAddress.InvalidAddress error) {
            return null;
        }
    }

    static void setServer(Context context, String origin) {
        store(context).edit().putString(SERVER, origin).apply();
    }

    private static SharedPreferences store(Context context) {
        return context.getSharedPreferences(FILE, Context.MODE_PRIVATE);
    }
}
