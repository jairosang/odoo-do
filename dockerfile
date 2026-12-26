# syntax=docker/dockerfile:1
FROM odoo:20.0 AS base
USER root
COPY requirements.txt /tmp/requirements.txt
RUN pip3 install --no-cache-dir --break-system-packages -r /tmp/requirements.txt \
 && (pip3 check || true)
USER odoo

FROM base AS dev
USER root
RUN pip3 install --no-cache-dir --break-system-packages debugpy
USER odoo

# The image that runs on a server, with the modules inside. The dev one mounts them instead.
FROM base AS prod
COPY addons /mnt/extra-addons
