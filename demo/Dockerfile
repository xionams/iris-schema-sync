FROM intersystemsdc/iris-community:2026.1
# The demo servers accept _SYSTEM / SYS at once. iris.init tells the image that first-start setup is done;
# without it this tag stops right after start.
RUN iris start IRIS quietly \
 && printf 'do ##class(Security.Users).UnExpireUserPasswords("*")\nhalt\n' | iris session IRIS -U %SYS \
 && iris stop IRIS quietly \
 && date > /usr/irissys/iris.init
