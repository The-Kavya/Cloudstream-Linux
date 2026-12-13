package android.content;

import java.util.HashMap;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

public interface SharedPreferences {
    Map<String, ?> getAll();
    boolean contains(String key);
    String getString(String key, String defValue);
    Set<String> getStringSet(String key, Set<String> defValues);
    int getInt(String key, int defValue);
    long getLong(String key, long defValue);
    float getFloat(String key, float defValue);
    boolean getBoolean(String key, boolean defValue);
    Editor edit();
    void registerOnSharedPreferenceChangeListener(OnSharedPreferenceChangeListener listener);
    void unregisterOnSharedPreferenceChangeListener(OnSharedPreferenceChangeListener listener);

    interface OnSharedPreferenceChangeListener {
        void onSharedPreferenceChanged(SharedPreferences sharedPreferences, String key);
    }

    interface Editor {
        Editor putString(String key, String value);
        Editor putStringSet(String key, Set<String> values);
        Editor putInt(String key, int value);
        Editor putLong(String key, long value);
        Editor putFloat(String key, float value);
        Editor putBoolean(String key, boolean value);
        Editor remove(String key);
        Editor clear();
        boolean commit();
        void apply();
    }

    class Impl implements SharedPreferences {
        private static final Map<String, SharedPreferences> INSTANCES = new ConcurrentHashMap<>();
        private final Map<String, Object> store = new ConcurrentHashMap<>();

        public static SharedPreferences forName(String name) {
            return INSTANCES.computeIfAbsent(name == null ? "default" : name, k -> new Impl());
        }

        @Override public Map<String, ?> getAll() { return new HashMap<>(store); }
        @Override public boolean contains(String key) { return store.containsKey(key); }
        @Override public String getString(String key, String defValue) {
            Object v = store.get(key);
            return v instanceof String ? (String) v : defValue;
        }
        @Override @SuppressWarnings("unchecked")
        public Set<String> getStringSet(String key, Set<String> defValues) {
            Object v = store.get(key);
            return v instanceof Set ? new HashSet<>((Set<String>) v) : defValues;
        }
        @Override public int getInt(String key, int defValue) {
            Object v = store.get(key);
            return v instanceof Integer ? (Integer) v : defValue;
        }
        @Override public long getLong(String key, long defValue) {
            Object v = store.get(key);
            return v instanceof Long ? (Long) v : defValue;
        }
        @Override public float getFloat(String key, float defValue) {
            Object v = store.get(key);
            return v instanceof Float ? (Float) v : defValue;
        }
        @Override public boolean getBoolean(String key, boolean defValue) {
            Object v = store.get(key);
            return v instanceof Boolean ? (Boolean) v : defValue;
        }
        @Override public Editor edit() { return new EditorImpl(store); }
        @Override public void registerOnSharedPreferenceChangeListener(OnSharedPreferenceChangeListener listener) {}
        @Override public void unregisterOnSharedPreferenceChangeListener(OnSharedPreferenceChangeListener listener) {}

        private static class EditorImpl implements Editor {
            private final Map<String, Object> store;
            EditorImpl(Map<String, Object> store) { this.store = store; }
            @Override public Editor putString(String k, String v) { if (v == null) store.remove(k); else store.put(k, v); return this; }
            @Override public Editor putStringSet(String k, Set<String> v) { if (v == null) store.remove(k); else store.put(k, new HashSet<>(v)); return this; }
            @Override public Editor putInt(String k, int v) { store.put(k, v); return this; }
            @Override public Editor putLong(String k, long v) { store.put(k, v); return this; }
            @Override public Editor putFloat(String k, float v) { store.put(k, v); return this; }
            @Override public Editor putBoolean(String k, boolean v) { store.put(k, v); return this; }
            @Override public Editor remove(String k) { store.remove(k); return this; }
            @Override public Editor clear() { store.clear(); return this; }
            @Override public boolean commit() { return true; }
            @Override public void apply() {}
        }
    }
}
