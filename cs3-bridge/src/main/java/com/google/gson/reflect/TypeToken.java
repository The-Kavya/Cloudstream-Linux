package com.google.gson.reflect;

import java.lang.reflect.GenericArrayType;
import java.lang.reflect.ParameterizedType;
import java.lang.reflect.Type;
import java.lang.reflect.WildcardType;

public class TypeToken<T> {
    private final Class<? super T> rawType;
    private final Type type;

    @SuppressWarnings("unchecked")
    protected TypeToken() {
        Type superclass = getClass().getGenericSuperclass();
        if (superclass instanceof ParameterizedType) {
            Type[] args = ((ParameterizedType) superclass).getActualTypeArguments();
            this.type = args.length > 0 ? args[0] : Object.class;
            this.rawType = (Class<? super T>) extractRawType(this.type);
        } else {
            this.type = Object.class;
            this.rawType = (Class<? super T>) Object.class;
        }
    }

    @SuppressWarnings("unchecked")
    private TypeToken(Type type) {
        this.type = type != null ? type : Object.class;
        this.rawType = (Class<? super T>) extractRawType(this.type);
    }

    public final Class<? super T> getRawType() {
        return rawType;
    }

    public final Type getType() {
        return type;
    }

    public static <T> TypeToken<T> get(Class<T> type) {
        return new TypeToken<>(type);
    }

    public static TypeToken<?> get(Type type) {
        return new TypeToken<>(type);
    }

    public static TypeToken<?> getParameterized(Type rawType, Type... typeArguments) {
        return new TypeToken<>(new ParameterizedType() {
            @Override
            public Type[] getActualTypeArguments() {
                return typeArguments;
            }

            @Override
            public Type getRawType() {
                return rawType;
            }

            @Override
            public Type getOwnerType() {
                return null;
            }
        });
    }

    public static TypeToken<?> getArray(Type componentType) {
        return new TypeToken<>((GenericArrayType) () -> componentType);
    }

    private static Class<?> extractRawType(Type type) {
        if (type instanceof Class<?>) {
            return (Class<?>) type;
        }
        if (type instanceof ParameterizedType) {
            Type raw = ((ParameterizedType) type).getRawType();
            return raw instanceof Class<?> ? (Class<?>) raw : Object.class;
        }
        if (type instanceof GenericArrayType) {
            return Object[].class;
        }
        if (type instanceof WildcardType) {
            Type[] upper = ((WildcardType) type).getUpperBounds();
            return upper.length > 0 ? extractRawType(upper[0]) : Object.class;
        }
        return Object.class;
    }
}
