package com.google.gson;

import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;

public final class JsonArray extends JsonElement implements Iterable<JsonElement> {
    private final List<JsonElement> elements = new ArrayList<>();

    public void add(Boolean bool) { elements.add(bool == null ? JsonNull.INSTANCE : new JsonPrimitive(bool)); }
    public void add(Character character) { elements.add(character == null ? JsonNull.INSTANCE : new JsonPrimitive(character)); }
    public void add(Number number) { elements.add(number == null ? JsonNull.INSTANCE : new JsonPrimitive(number)); }
    public void add(String string) { elements.add(string == null ? JsonNull.INSTANCE : new JsonPrimitive(string)); }
    public void add(JsonElement element) { elements.add(element == null ? JsonNull.INSTANCE : element); }

    public void addAll(JsonArray array) {
        if (array != null) elements.addAll(array.elements);
    }

    public JsonElement get(int i) { return elements.get(i); }
    public int size() { return elements.size(); }
    public boolean isEmpty() { return elements.isEmpty(); }
    public JsonElement remove(int index) { return elements.remove(index); }
    public boolean remove(JsonElement element) { return elements.remove(element); }

    @Override
    public String getAsString() {
        if (elements.size() == 1) return elements.get(0).getAsString();
        throw new IllegalStateException();
    }

    @Override
    public Iterator<JsonElement> iterator() { return elements.iterator(); }

    @Override
    public String toString() {
        StringBuilder sb = new StringBuilder("[");
        for (int i = 0; i < elements.size(); i++) {
            if (i > 0) sb.append(",");
            sb.append(elements.get(i));
        }
        return sb.append("]").toString();
    }
}
