import re
import time

from direct.directnotify import DirectNotifyGlobal
from direct.distributed.DistributedObjectGlobalUD import DistributedObjectGlobalUD
# TODO: OTP should not depend on Toontown... Hrrm.
from toontown.chat.TTWhiteList import TTWhiteList
from toontown.chat.TTSequenceList import TTSequenceList
from otp.distributed import OtpDoGlobals

# Minimum admin access required to talk in each staff chat mode. Must match
# the checks in the ~chatmode magic word and the staff channel subscriptions
# in ClientServicesManagerUD.
CHAT_MODE_MIN_ACCESS = {
    1 : 200,
    2 : 400,
    3 : 500,
}

class ChatAgentUD(DistributedObjectGlobalUD):
    notify = DirectNotifyGlobal.directNotify.newCategory("ChatAgentUD")

    def announceGenerate(self):
        DistributedObjectGlobalUD.announceGenerate(self)
        self.wantBlacklistSequence = config.GetBool('want-blacklist-sequence', True)
        self.wantWhitelist = config.GetBool('want-whitelist', True)
        if self.wantWhitelist:
            self.whiteList = TTWhiteList()
            if self.wantBlacklistSequence:
                self.sequenceList = TTSequenceList()
        self.chatMode2channel = {
            1 : OtpDoGlobals.OTP_MOD_CHANNEL,
            2 : OtpDoGlobals.OTP_ADMIN_CHANNEL,
            3 : OtpDoGlobals.OTP_SYSADMIN_CHANNEL,
        }
        self.chatMode2prefix = {
            1 : "[MOD] ",
            2 : "[ADMIN] ",
            3 : "[SYSADMIN] ",
        }

        # avId -> admin access, filled in by the CSM when an avatar is played.
        # The client picks its chat mode, so the server must check it.
        self.avId2adminAccess = {}

        # Flood protection: at most floodCount messages per floodWindow seconds.
        self.floodCount = config.GetInt('chat-flood-count', 8)
        self.floodWindow = config.GetFloat('chat-flood-window', 5.0)
        self.avId2chatTimes = {}

        self.air.netMessenger.accept('avatarOffline', self, self.unregisterAvatar)

    def registerAvatar(self, avId, adminAccess):
        self.avId2adminAccess[avId] = adminAccess

    def unregisterAvatar(self, avId):
        self.avId2adminAccess.pop(avId, None)
        self.avId2chatTimes.pop(avId, None)

    def getAdminAccess(self, avId):
        return self.avId2adminAccess.get(avId, 0)

    def checkFlood(self, sender):
        # Returns True if the sender may chat right now.
        if self.floodCount <= 0:
            return True
        now = time.time()
        times = [t for t in self.avId2chatTimes.get(sender, []) if now - t < self.floodWindow]
        if len(times) >= self.floodCount:
            self.avId2chatTimes[sender] = times
            return False
        times.append(now)
        self.avId2chatTimes[sender] = times
        return True

    def getSender(self, message):
        sender = self.air.getAvatarIdFromSender()
        if sender == 0:
            self.air.writeServerEvent('suspicious', accId=self.air.getAccountIdFromSender(),
                                         issue='Account sent chat without an avatar', message=message)
            return 0
        if not self.checkFlood(sender):
            self.air.writeServerEvent('chat-flood', avId=sender, msg=message)
            return 0
        return sender

    # Open chat
    def chatMessage(self, message, chatMode):
        sender = self.getSender(message)
        if not sender:
            return

        if chatMode != 0:
            # Staff chat skips the filter, so only staff may use it.
            minAccess = CHAT_MODE_MIN_ACCESS.get(chatMode)
            if minAccess is None or self.getAdminAccess(sender) < minAccess:
                self.air.writeServerEvent('suspicious', avId=sender,
                                          issue='Sent chat in chat mode %s without access' % chatMode,
                                          message=message)
                return

        if self.wantWhitelist:
            cleanMessage, modifications = self.cleanWhitelist(message)
        else:
            cleanMessage, modifications = message, []
        self.air.writeServerEvent('chat-said', avId=sender, chatMode=chatMode, msg=message, cleanMsg=cleanMessage)

        # TODO: The above is probably a little too ugly for my taste... Maybe AIR
        # should be given an API for sending updates for unknown objects?
        if chatMode != 0:
            # Staff messages do not need to be cleaned. [TODO: Blacklist this?]
            if message.startswith('.'):
                # This is a thought bubble, move the point to the start.
                cleanMessage = '.' + self.chatMode2prefix.get(chatMode, "") + message[1:]
            else:
                cleanMessage = self.chatMode2prefix.get(chatMode, "") + message
            modifications = []
        DistributedAvatar = self.air.dclassesByName['DistributedAvatarUD']
        dg = DistributedAvatar.aiFormatUpdate('setTalk', sender, self.chatMode2channel.get(chatMode, sender),
                                              self.air.ourChannel,
                                              [0, 0, '', cleanMessage, modifications, 0])
        self.air.send(dg)

    # Regular filtered chat
    def whisperMessage(self, receiverAvId, message):
        sender = self.getSender(message)
        if not sender:
            return

        self.sendFilteredWhisper(sender, receiverAvId, message)

    def sendFilteredWhisper(self, sender, receiverAvId, message):
        if self.wantWhitelist:
            cleanMessage, modifications = self.cleanWhitelist(message)
        else:
            cleanMessage, modifications = message, []
        # Maybe a better "cleaner" way of doing this, but it works
        self.air.writeServerEvent('whisper-said', avId=sender, reciever=receiverAvId, msg=message, cleanMsg=cleanMessage)
        DistributedAvatar = self.air.dclassesByName['DistributedAvatarUD']
        dg = DistributedAvatar.aiFormatUpdate('setTalkWhisper', receiverAvId, receiverAvId, self.air.ourChannel,
                                            [sender, sender, '', cleanMessage, modifications, 0])
        self.air.send(dg)

    # True friend unfiltered chat
    def sfWhisperMessage(self, receiverAvId, message):
        sender = self.getSender(message)
        if not sender:
            return

        # This skips the whitelist, so the client's word that the receiver is
        # a true friend is not enough. Read the sender's friends list from the
        # database before sending anything unfiltered.
        def handleSender(dclass, fields):
            if dclass != self.air.dclassesByName['DistributedToonUD']:
                return
            friendsList = fields.get('setFriendsList', ([],))[0]
            isTrueFriend = False
            for friendId, friendType in friendsList:
                if friendId == receiverAvId and friendType:
                    isTrueFriend = True
                    break

            if not isTrueFriend:
                self.air.writeServerEvent('suspicious', avId=sender,
                                          issue='Sent true friend whisper to %s, who is not a true friend' % receiverAvId,
                                          message=message)
                # Deliver it the normal, filtered way instead.
                self.sendFilteredWhisper(sender, receiverAvId, message)
                return

            cleanMessage = self.cleanBlacklist(message)

            self.air.writeServerEvent('sf-whisper-said', avId=sender, reciever=receiverAvId, msg=message, cleanMsg=cleanMessage)
            DistributedAvatar = self.air.dclassesByName['DistributedAvatarUD']
            dg = DistributedAvatar.aiFormatUpdate('setTalkWhisper', receiverAvId, receiverAvId, self.air.ourChannel,
                                                [sender, sender, '', cleanMessage, [], 0])
            self.air.send(dg)

        self.air.dbInterface.queryObject(self.air.dbId, sender, handleSender)

    # Filter the chat message
    def cleanWhitelist(self, message):
        modifications = []
        words = message.split(' ')
        offset = 0
        for word in words:
            if word and not self.whiteList.isWord(word):
                modifications.append((offset, offset+len(word)-1))
            offset += len(word) + 1

        cleanMessage = message
        if self.wantBlacklistSequence:
            modifications += self.cleanSequences(cleanMessage)

        for modStart, modStop in modifications:
            # Traverse through modification list and replace the characters of non-whitelisted words and/or blacklisted sequences with asterisks.
            cleanMessage = cleanMessage[:modStart] + '*' * (modStop - modStart + 1) + cleanMessage[modStop + 1:]

        return (cleanMessage, modifications)

    # Check the black list for black-listed words
    def cleanBlacklist(self, message):
        # We don't have a black list so we just return the full message
        return message

    # Check for black-listed word sequences and scrub accordingly.
    def cleanSequences(self, message):
        # Use each word's real position in the message, so extra spaces or
        # other whitespace can't shift the asterisks off the sequence, and
        # compare words the same way the whitelist does, so punctuation such
        # as "word seq!" can't slip a sequence through.
        modifications = []
        matches = list(re.finditer(r'\S+', message))
        words = [self.whiteList.cleanText(match.group()) for match in matches]
        for wordit in xrange(len(words)):
            seqlist = self.sequenceList.getList(words[wordit])
            for sequence in seqlist:
                splitseq = sequence.split()
                if not splitseq:
                    continue
                end = wordit + 1 + len(splitseq)
                if end > len(words):
                    continue
                if words[wordit + 1:end] == splitseq:
                    modifications.append((matches[wordit].start(), matches[end - 1].end() - 1))

        return modifications
