# SPDX-License-Identifier: GPL-3.0-or-later
"""Wire subset of CoolerControl's v1 device-service protobufs.

The field tags come from cc-plugins/proto. Build the descriptors at import
so an installation needs the protobuf runtime only.
"""

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory

SERVICE = "coolercontrol.device_service.v1.DeviceService"
F = descriptor_pb2.FieldDescriptorProto
schema = descriptor_pb2.FileDescriptorProto(name="lhm_device.proto", syntax="proto2")


def message(name, *fields, parent=schema):
    messages = parent.message_type if parent is schema else parent.nested_type
    descriptor = messages.add(name=name)
    for number, (field_name, field_type) in enumerate(fields, 1):
        if field_type is None:
            continue
        field = descriptor.field.add(name=field_name, number=number)
        if isinstance(field_type, str):
            repeated = field_type.startswith("*")
            field.label = F.LABEL_REPEATED if repeated else F.LABEL_OPTIONAL
            field.type = F.TYPE_MESSAGE
            field.type_name = field_type.removeprefix("*")
        else:
            field.label = F.LABEL_OPTIONAL
            field.type = field_type
    return descriptor


message("HealthResponse", ("name", F.TYPE_STRING), ("version", F.TYPE_STRING),
        ("status", F.TYPE_INT32), ("uptime_seconds", F.TYPE_UINT64))
message("Empty")
message("DeviceRequest", ("device_id", F.TYPE_STRING))
message("ListDevicesResponse", ("devices", "*Device"))
message("Device", ("uid", None), ("id", F.TYPE_STRING), ("name", F.TYPE_STRING),
        ("uid_info", F.TYPE_STRING), ("info", "DeviceInfo"))
info = message("DeviceInfo", ("channels", "*ChannelsEntry"), ("temps", "*TempsEntry"))
message("ChannelsEntry", ("key", F.TYPE_STRING), ("value", "ChannelInfo"),
        parent=info).options.map_entry = True
message("TempsEntry", ("key", F.TYPE_STRING), ("value", "TempInfo"),
        parent=info).options.map_entry = True
message("ChannelInfo", ("label", F.TYPE_STRING), ("reserved", None),
        ("speed_options", "SpeedOptions"))
message("SpeedOptions", ("min_duty", F.TYPE_UINT32), ("max_duty", F.TYPE_UINT32),
        ("fixed_enabled", F.TYPE_BOOL))
message("TempInfo", ("label", F.TYPE_STRING), ("number", F.TYPE_UINT32))
message("StatusResponse", ("status", "*Status"))
status = message("Status", ("id", F.TYPE_STRING), ("temp", F.TYPE_DOUBLE),
                 ("speed", "FanSpeed"), ("mhz", F.TYPE_UINT32), ("watts", F.TYPE_DOUBLE))
status.oneof_decl.add(name="metric")
for field in status.field[1:]:
    field.oneof_index = 0
message("FanSpeed", ("duty", F.TYPE_DOUBLE), ("rpm", F.TYPE_UINT32), parent=status)

pool = descriptor_pool.DescriptorPool()
pool.Add(schema)


def message_class(name):
    descriptor = pool.FindMessageTypeByName(name)
    if hasattr(message_factory, "GetMessageClass"):
        return message_factory.GetMessageClass(descriptor)
    return message_factory.MessageFactory(pool).GetPrototype(descriptor)


Empty = message_class("Empty")
DeviceRequest = message_class("DeviceRequest")
HealthResponse = message_class("HealthResponse")
ListDevicesResponse = message_class("ListDevicesResponse")
StatusResponse = message_class("StatusResponse")
