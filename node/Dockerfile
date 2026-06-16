# Multi-stage build: compile with Gradle wrapper, run on a slim JRE.
# The compiled JAR is parameter-agnostic; PEAONT_L/F/K/E and peer URLs are
# read from env at startup, so the same image runs as nodo01..nodo04.
FROM eclipse-temurin:17-jdk AS build
WORKDIR /src
COPY gradle gradle
COPY gradlew settings.gradle build.gradle ./
COPY src src
RUN ./gradlew --no-daemon bootJar -x test

FROM eclipse-temurin:17-jre
WORKDIR /app
COPY --from=build /src/build/libs/node.jar /app/node.jar
EXPOSE 8080
ENTRYPOINT ["java", \
    "-XX:+UnlockDiagnosticVMOptions", "-XX:+UseAES", "-XX:+UseAESIntrinsics", \
    "-jar", "/app/node.jar"]
